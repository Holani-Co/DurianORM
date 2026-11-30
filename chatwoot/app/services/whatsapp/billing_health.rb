# Durian — WhatsApp billing / sending health for one WhatsApp Cloud inbox.
#
# Meta stops EVERY outgoing message of a number when its WhatsApp Business
# account has an unpaid bill (error 131042) — replies, AI answers, CRM follow-ups
# and campaigns all fail while incoming messages keep arriving, so the inbox
# looks normal. This reads the failures ORM already stores (messages and
# campaign deliveries), decides whether the number is blocked right now, and
# reads Meta's spend figures. Used by Whatsapp::BillingAlertJob (the email) and
# Settings → WhatsApp Billing. Meta does not expose the remaining balance to our
# token (it needs Business Solution Provider rights), so spend is all we show.
class Whatsapp::BillingHealth
  TZ = 'Asia/Kolkata'.freeze
  LOOKBACK = 14.days

  BLOCKING = Whatsapp::BillingErrors::BLOCKING

  def self.inboxes(account = nil)
    scope = Inbox.where(channel_type: 'Channel::Whatsapp')
    scope = scope.where(account_id: account.id) if account
    scope.includes(:channel).select { |inbox| inbox.channel.provider == 'whatsapp_cloud' }
  end

  def initialize(inbox)
    @inbox = inbox
    @channel = inbox.channel
  end

  attr_reader :inbox

  def waba_id
    @channel.provider_config['business_account_id']
  end

  def phone
    @channel.phone_number
  end

  # Blocking failures at or after `since`, newest last: [{at:, code:, reason:, what:, customer:, phone:, conversation:, link:}]
  def blocking_failures(since)
    (message_failures(since, blocking_only: true) + campaign_failures(since, blocking_only: true))
      .select { |f| BLOCKING.key?(f[:code]) }.sort_by { |f| f[:at] }
  end

  # { blocked:, code:, since:, last_failure_at:, last_delivered_at: } — blocked while the latest
  # blocking failure is newer than the latest message that was sent after it and delivered.
  def status
    last = blocking_failures(LOOKBACK.ago).last
    delivered = last_delivered_at
    return { blocked: false, last_delivered_at: delivered } if last.nil? || (delivered && delivered > last[:at])

    { blocked: true, code: last[:code], since: streak_start(last[:at]), last_failure_at: last[:at], last_delivered_at: delivered }
  end

  def pay_link
    business = owner_business_id
    query = { business_id: business, asset_id: waba_id, wizard_name: 'PAY_NOW', account_type: 'whatsapp-business-account' }.compact
    "https://business.facebook.com/billing_hub/accounts/details/?#{query.to_query}"
  end

  # All failures (blocking + routine) per IST day and reason over the lookback.
  def failures_by_day
    rows = message_failures(LOOKBACK.ago) + campaign_failures(LOOKBACK.ago)
    rows.group_by { |f| [f[:at].in_time_zone(TZ).to_date.to_s, f[:reason], BLOCKING.key?(f[:code])] }
        .map { |(date, reason, blocking), list| { date: date, reason: reason, blocking: blocking, count: list.size } }
        .sort_by { |r| [r[:date], -r[:count]] }.reverse
  end

  # Meta's own spend figures for this WhatsApp Business account (INR), cached for 30 minutes.
  def spend
    Rails.cache.fetch("whatsapp_billing:spend:#{waba_id}", expires_in: 30.minutes) { fetch_spend }
  rescue StandardError => e
    Rails.logger.warn("[whatsapp billing] spend unavailable for #{waba_id}: #{e.message}")
    nil
  end

  private

  def message_failures(since, blocking_only: false)
    scope = Message.where(inbox_id: @inbox.id, message_type: :outgoing, status: :failed).where('messages.updated_at >= ?', since)
    if blocking_only
      # "131042: Business…" from status webhooks, "(#131042) …" from a refused send, or a dead token.
      scope = scope.where("messages.content_attributes::text ~ ? OR messages.content_attributes::text ILIKE '%access token%'",
                          "(\\m|#)(#{BLOCKING.keys.join('|')})(:|\\))")
    end
    scope.reorder(:updated_at).preload(:sender, conversation: :contact).map { |msg| message_row(msg) }
  end

  def message_row(msg)
    code = Whatsapp::BillingErrors.code_of(msg.external_error)
    contact = msg.conversation&.contact
    { at: msg.updated_at, code: code.to_s, reason: Whatsapp::BillingErrors.reason_for(code, msg.external_error), what: message_kind(msg),
      customer: contact&.name, phone: contact&.phone_number, conversation: msg.conversation&.display_id,
      link: conversation_link(msg.conversation) }
  end

  def message_kind(msg)
    template = msg.additional_attributes&.dig('template_params', 'name')
    return "Template: #{template}" if template.present?
    return 'AI reply to the customer' if ai_reply?(msg)
    return "Reply by #{msg.sender.name}" if msg.sender.is_a?(User) && msg.sender.custom_attributes&.dig('os_kind') != 'service'

    'Automatic message (bot)'
  end

  def ai_reply?(msg)
    attrs = msg.content_attributes
    attrs.is_a?(Hash) && attrs['source'].to_s == 'ai_auto_reply'
  end

  def campaign_failures(since, blocking_only: false)
    scope = CampaignDelivery.joins(:campaign).where(campaigns: { inbox_id: @inbox.id }, status: 'failed')
                            .where('campaign_deliveries.failed_at >= ?', since)
    scope = scope.where(error_code: BLOCKING.keys) if blocking_only
    scope.preload(:campaign, :contact).map do |d|
      { at: d.failed_at, code: d.error_code.to_s, reason: Whatsapp::BillingErrors.reason_for(d.error_code, d.error_message),
        what: "Campaign: #{d.campaign.title}", customer: d.contact&.name, phone: d.phone_number, conversation: nil, link: nil }
    end
  end

  # A message SENT after a time and delivered proves the number works again.
  def last_delivered_at
    [Message.where(inbox_id: @inbox.id, message_type: :outgoing, status: %i[delivered read])
            .where('messages.created_at >= ?', LOOKBACK.ago).maximum(:created_at),
     CampaignDelivery.joins(:campaign).where(campaigns: { inbox_id: @inbox.id })
                     .where('campaign_deliveries.delivered_at >= ?', LOOKBACK.ago).maximum(:sent_at)].compact.max
  end

  # The first blocking failure after the last delivery before `last_at`.
  def streak_start(last_at)
    delivered_before = Message.where(inbox_id: @inbox.id, message_type: :outgoing, status: %i[delivered read])
                              .where('messages.created_at < ?', last_at).where('messages.created_at >= ?', LOOKBACK.ago)
                              .maximum(:created_at)
    blocking_failures(delivered_before || LOOKBACK.ago).first&.dig(:at) || last_at
  end

  def conversation_link(conversation)
    return if conversation.nil?

    "#{ENV.fetch('FRONTEND_URL', '')}/app/accounts/#{conversation.account_id}/conversations/#{conversation.display_id}"
  end

  def owner_business_id
    Rails.cache.fetch("whatsapp_billing:owner:#{waba_id}", expires_in: 1.day) do
      graph_get(waba_id, fields: 'owner_business_info').dig('owner_business_info', 'id')
    end
  rescue StandardError
    nil
  end

  def fetch_spend
    now = Time.current.in_time_zone(TZ)
    today = now.beginning_of_day
    points = spend_points([now.beginning_of_month, today - 6.days].min, now)
    { currency: 'INR', today: spend_sum(points, today), last_7_days: spend_sum(points, today - 6.days),
      this_month: spend_sum(points, now.beginning_of_month), as_of: now.iso8601 }
  end

  # Meta's daily cost per pricing category (days start at midnight IST for an INR account).
  def spend_points(from, till)
    field = "pricing_analytics.start(#{from.to_i}).end(#{till.to_i}).granularity(DAILY).dimensions([\"PRICING_CATEGORY\"])"
    Array(graph_get(waba_id, fields: field).dig('pricing_analytics', 'data', 0, 'data_points'))
  end

  def spend_sum(points, from)
    list = points.select { |p| p['start'].to_i >= from.to_i }
    { total: list.sum { |p| p['cost'].to_f }.round(2), messages: list.sum { |p| p['volume'].to_i },
      by_category: list.group_by { |p| p['pricing_category'] }.transform_values { |l| l.sum { |p| p['cost'].to_f }.round(2) } }
  end

  def graph_get(path, params)
    version = GlobalConfigService.load('WHATSAPP_API_VERSION', 'v22.0')
    response = HTTParty.get("#{ENV.fetch('WHATSAPP_CLOUD_BASE_URL', 'https://graph.facebook.com')}/#{version}/#{path}",
                            query: params, headers: { 'Authorization' => "Bearer #{@channel.provider_config['api_key']}" }, timeout: 15)
    raise "Meta #{response.code}: #{response.parsed_response&.dig('error', 'message')}" unless response.success?

    response.parsed_response
  end
end
