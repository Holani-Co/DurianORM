class Reports::CampaignChatsMailer < ApplicationMailer
  # day: the India-time date the chats were auto-resolved on.
  def daily_report(account, recipients, day)
    return unless smtp_config_set_or_development?

    chats = Reports::CampaignChats.new(account: account, conversations: auto_resolved_on(account, day))
    return if chats.rows.empty?

    @day_label = day.strftime('%d %B %Y')
    @total = chats.rows.size
    @campaigns = chats.summary.map { |line| { 'name' => line[:campaign], 'count' => line[:chats] } }
    attachments["durian-campaign-chats-#{day}.xlsx"] = {
      mime_type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
      content: Reports::CampaignChatsXlsx.new(account: account, chats: chats).render
    }
    send_mail_with_liquid(to: recipients, subject: "Campaign chats auto-resolved - #{@day_label} (#{@total})")
  end

  private

  def auto_resolved_on(account, day)
    start = day.in_time_zone('Asia/Kolkata')
    account.conversations.where("(conversations.additional_attributes ->> '#{Reports::CampaignChats::AUTO_RESOLVED_AT}')::timestamptz >= ? " \
                                "AND (conversations.additional_attributes ->> '#{Reports::CampaignChats::AUTO_RESOLVED_AT}')::timestamptz < ?",
                                start, start + 1.day)
  end

  def liquid_locals
    super.merge(day_label: @day_label, total: @total, campaigns: @campaigns)
  end
end
