# Records WHICH quick-reply button a campaign recipient tapped ("I'll Visit the
# Expo", "Not exploring this anymore") on their campaign delivery, so the
# campaign report can show who chose what — it used to show only "replied".
#
# The delivery is the one the tap answers: the campaign message WhatsApp quotes
# (context.id = our meta_message_id) when present, else this contact's latest
# campaign message in this inbox within the reply window. A tap is the button
# payload WhatsApp sends, or a text that is exactly one of the campaign's
# quick-reply labels. The first button a recipient taps is kept.
class Whatsapp::CampaignButtonReplyService
  WINDOW = Whatsapp::CampaignReplyAttributionService::ATTRIBUTION_WINDOW

  def initialize(inbox:, contact:, message:, message_payload: {})
    @inbox = inbox
    @contact = contact
    @message = message
    @payload = message_payload || {}
  end

  def perform
    delivery = quoted_delivery || latest_delivery
    return if delivery.blank? || delivery.reply_button.present?

    button = tapped_button(delivery.campaign)
    return if button.blank?

    delivery.update!(reply_button: button, reply_button_at: @message.created_at)
    delivery
  end

  def self.normalize(text)
    text.to_s.tr('‘’', "''").squish.downcase.delete_suffix('.').delete_suffix('!')
  end

  private

  def tapped_button(campaign)
    labels = campaign.quick_reply_buttons
    said = self.class.normalize(payload_button || @message.content)
    labels.find { |label| self.class.normalize(label) == said } || payload_button.presence
  end

  def payload_button
    dig(:button, :text) || dig(:interactive, :button_reply, :title)
  end

  # The inbound payload arrives with symbol keys (see ConsentCaptureService);
  # string keys are accepted too.
  def dig(*keys)
    @payload.dig(*keys) || @payload.dig(*keys.map(&:to_s))
  rescue TypeError
    nil
  end

  def quoted_delivery
    quoted = dig(:context, :id)
    return if quoted.blank?

    @contact.campaign_deliveries.find_by(meta_message_id: quoted)
  end

  def latest_delivery
    received = @message.created_at
    @contact.campaign_deliveries.joins(:campaign)
            .where(campaigns: { inbox_id: @inbox.id })
            .where(sent_at: (received - WINDOW)..received)
            .order(sent_at: :desc)
            .first
  end
end
