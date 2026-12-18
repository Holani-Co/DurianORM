# Durian — the WhatsApp chats CRM automation opened for a new Zoho deal
# (ISS-944). Each such message leaves an internal note naming the deal and its
# lead source: "📲 CRM automation: sent `…` — new deal D-123 (FB Campaign Form)
# (rule …)". The lead source is what Durian calls the campaign.
#
# One query for the Reports → Campaign Chats page, its Excel, the daily email
# and the auto-resolve job, so the report always matches what was closed.
class Reports::CampaignChats
  AUTO_RESOLVED_AT = 'campaign_auto_resolved_at'.freeze
  NOTE_LIKE = '%CRM automation: sent%new deal %'.freeze
  NOTE_REGEX = 'new deal (\S+) \((.+?)\) \(rule'.freeze
  STATUSES = %w[auto_resolved resolved open].freeze
  ANY_CAMPAIGN = '*'.freeze
  AUTOMATION_LIKE = '%CRM automation: sent%'.freeze

  Row = Struct.new(:conversation, :campaign, :deal_no, :deal_at, :last_customer_at, :resolved_at, :auto_resolved, keyword_init: true) do
    def replied?
      last_customer_at.present?
    end

    def outcome
      return 'open' unless conversation.resolved?

      auto_resolved ? 'auto_resolved' : 'resolved'
    end
  end

  # range: when the deal's message went out. campaign: a lead source, nil = all.
  def initialize(account:, range: nil, campaign: nil, conversations: nil)
    @account = account
    @range = range
    @campaign = campaign.presence
    @conversations = conversations
  end

  # Chats the customer never wrote in, nobody is assigned to, and whose deal
  # message is older than `before` — the ones the auto-resolve job closes.
  # campaigns ["*"]: every chat a CRM automation wrote in (any lead source,
  # nurture-only too) whose last outgoing message is older than `before`.
  def self.resolvable(account:, campaigns:, inbox_ids:, before:, limit:)
    open_chats = account.conversations.open.where(inbox_id: inbox_ids, assignee_id: nil)
                        .where.not(id: Message.incoming.where(inbox_id: inbox_ids).reorder(nil).select(:conversation_id))
    ids = if campaigns.include?(ANY_CAMPAIGN)
            quiet_automation_chats(open_chats, before, limit)
          else
            new(account: account, conversations: open_chats).deals
                                                            .select { |d| campaigns.include?(d[:campaign]) && d[:at] < before }
                                                            .sort_by { |d| d[:at] }.first(limit).pluck(:conversation_id)
          end
    account.conversations.where(id: ids)
  end

  def self.quiet_automation_chats(chats, before, limit)
    automated = Message.where(private: true).where('messages.content LIKE ?', AUTOMATION_LIKE).reorder(nil).select(:conversation_id)
    Message.outgoing.where(conversation_id: chats.where(id: automated).select(:id)).reorder(nil)
           .group(:conversation_id).having('MAX(messages.created_at) < ?', before)
           .order(Arel.sql('MAX(messages.created_at)')).limit(limit).pluck(:conversation_id)
  end

  def rows
    @rows ||= begin
      found = deals
      ids = found.pluck(:conversation_id)
      chats = @account.conversations.where(id: ids).preload(:contact, :inbox, :assignee).index_by(&:id)
      replies = last_customer_messages(ids)
      resolved = last_resolutions(ids)
      found.filter_map { |deal| build_row(deal, chats, replies, resolved) }.sort_by(&:deal_at)
    end
  end

  # [{ campaign:, chats:, replied:, open:, auto_resolved:, resolved: }], largest first.
  def summary
    rows.group_by(&:campaign).map { |campaign, list| { campaign: campaign }.merge(self.class.counts(list)) }
        .sort_by { |line| [-line[:chats], line[:campaign]] }
  end

  def totals
    self.class.counts(rows)
  end

  def self.counts(list)
    outcomes = list.map(&:outcome).tally
    { chats: list.size, replied: list.count(&:replied?) }.merge(STATUSES.to_h { |s| [s.to_sym, outcomes[s] || 0] })
  end

  # The newest new-deal message of each chat.
  def deals
    notes = Message.where(account_id: @account.id, private: true).where('messages.content LIKE ?', NOTE_LIKE)
    notes = notes.where(created_at: @range) if @range
    notes = notes.where(conversation_id: @conversations.select(:id)) if @conversations
    notes.reorder(:id).pluck(:conversation_id, :created_at, Arel.sql("regexp_match(messages.content, '#{NOTE_REGEX}')"))
         .filter_map { |conv_id, at, (deal_no, campaign)| { conversation_id: conv_id, at: at, deal_no: deal_no, campaign: campaign } if campaign }
         .select { |deal| @campaign.nil? || deal[:campaign] == @campaign }
         .index_by { |deal| deal[:conversation_id] }.values
  end

  private

  def build_row(deal, chats, replies, resolved)
    conv = chats[deal[:conversation_id]]
    return unless conv

    auto_at = auto_resolved_time(conv)
    replied_at = replies[conv.id] if replies[conv.id].to_i >= deal[:at].to_i
    Row.new(conversation: conv, campaign: deal[:campaign], deal_no: deal[:deal_no], deal_at: deal[:at],
            last_customer_at: replied_at, resolved_at: (resolved[conv.id] || auto_at if conv.resolved?),
            auto_resolved: auto_at.present? && replied_at.to_i < auto_at.to_i)
  end

  def auto_resolved_time(conv)
    value = (conv.additional_attributes || {})[AUTO_RESOLVED_AT]
    value.present? ? Time.zone.parse(value) : nil
  end

  def last_customer_messages(ids)
    Message.incoming.where(conversation_id: ids).reorder(nil).group(:conversation_id).maximum(:created_at)
  end

  def last_resolutions(ids)
    ReportingEvent.where(conversation_id: ids, name: 'conversation_resolved').group(:conversation_id).maximum(:event_end_time)
  end
end
