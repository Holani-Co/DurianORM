# Every morning: the Google Reviews report for this month so far (1st → yesterday;
# on the 1st, the whole previous month) in Durian's monthly sheet layout.
class Reports::SendDailyGoogleReviewsReportJob < ApplicationJob
  queue_as :scheduled_jobs

  DEFAULT_RECIPIENTS = %w[shilpa@durian.in].freeze

  def perform
    till = Date.yesterday
    since = till.beginning_of_month

    Account.joins(:inboxes).where(inboxes: { name: Reports::SendMonthlyGoogleReviewsReportJob::GOOGLE_REVIEWS_INBOX_NAME })
           .distinct.find_each do |account|
      Reports::GoogleReviewsMailer.with(account: account).daily_report(account, recipients, since, till).deliver_now
    end
  end

  private

  def recipients
    ENV.fetch('GOOGLE_REVIEWS_DAILY_REPORT_RECIPIENTS', DEFAULT_RECIPIENTS.join(',')).split(',').map(&:strip).compact_blank.uniq
  end
end
