# Posts the data export log entries that are waiting (ISS-601, DurianOs::DataExports): queued when a file leaves ORM,
# and every 5 minutes from config/schedule.yml so an entry kept while Durian OS was unreachable goes once it answers.
# Never retried by Sidekiq: the table keeps every entry and the next run sends it.
class DurianOs::DataExportsJob < ApplicationJob
  queue_as :default

  def perform
    DurianOs::DataExports.send_due
  rescue StandardError => e
    Rails.logger.error("[DurianOS] export sender: #{e.class}: #{e.message.to_s.first(200)}")
  end
end
