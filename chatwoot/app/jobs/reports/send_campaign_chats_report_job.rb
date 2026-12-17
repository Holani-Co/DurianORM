# Emails the campaign chats auto-resolved the previous day, India time (~9:30 AM
# IST via config/schedule.yml): the count per campaign and an Excel with each
# chat ID (ISS-944). Nothing is sent without CRM_CHAT_REPORT_RECIPIENTS
# (comma-separated) or on a day nothing was resolved.
class Reports::SendCampaignChatsReportJob < ApplicationJob
  queue_as :scheduled_jobs

  ACCOUNT_ID = ENV.fetch('ORM_ACCOUNT_ID', '1').to_i

  def perform(date: nil)
    recipients = ENV.fetch('CRM_CHAT_REPORT_RECIPIENTS', '').split(',').map(&:strip).compact_blank.uniq
    account = Account.find_by(id: ACCOUNT_ID)
    return if recipients.empty? || account.nil?

    day = date ? Date.parse(date) : Time.current.in_time_zone('Asia/Kolkata').to_date - 1
    Reports::CampaignChatsMailer.with(account: account).daily_report(account, recipients, day).deliver_now
  end
end
