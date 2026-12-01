# Durian — emails the team when a WhatsApp number stops sending (every 5 minutes via config/schedule.yml).
#
# For each WhatsApp Cloud inbox (Whatsapp::BillingHealth):
#   • blocked, not alerted yet      → "messages are NOT going" email with the reason, the Pay Now link and
#                                      every failed message so far (Excel attached);
#   • still blocked, new failures   → a reminder at most every WHATSAPP_ALERT_REMINDER_HOURS (default 5)
#                                      listing the new failures;
#   • a template sent later delivers → "WhatsApp is sending again" email, state cleared (free 24-hour
#                                      replies still deliver during a 131042 block, so they do not count).
# Only number-wide errors alert (payment 131042, account locked, token dead …); everyday per-customer failures
# do not. Recipients: WHATSAPP_ALERT_TO, WHATSAPP_ALERT_CC (comma-separated). With no WHATSAPP_ALERT_TO nothing is sent.
class Whatsapp::BillingAlertJob < ApplicationJob
  queue_as :scheduled_jobs

  DEFAULT_REMINDER_HOURS = 5
  STATE_TTL = 30.days

  def perform
    return if recipients[:to].empty?

    Whatsapp::BillingHealth.inboxes.each { |inbox| check(Whatsapp::BillingHealth.new(inbox)) }
  end

  private

  def check(health)
    status = health.status
    state = load_state(health.inbox)
    if status[:blocked]
      alert_blocked(health, status, state)
    elsif state
      send_alert(:resolved, health, status.merge(since: Time.zone.parse(state['since'])), [])
      Redis::Alfred.delete(key(health.inbox))
    end
  rescue StandardError => e
    Rails.logger.error("[whatsapp billing alert] inbox #{health.inbox.id}: #{e.class} #{e.message}")
  end

  def alert_blocked(health, status, state)
    return alert_started(health, status) if state.nil?
    return if Time.zone.parse(state['last_email_at']) > reminder_every.ago

    failures = health.blocking_failures(Time.zone.parse(state['cursor']) + 0.001)
    return if failures.empty?

    send_alert(:reminder, health, status.merge(since: Time.zone.parse(state['since'])), failures)
    save_state(health.inbox, state['since'], failures.last[:at])
  end

  def alert_started(health, status)
    failures = health.blocking_failures(status[:since])
    send_alert(:started, health, status, failures)
    save_state(health.inbox, status[:since].iso8601(3), failures.last&.dig(:at) || status[:last_failure_at])
  end

  def send_alert(kind, health, status, failures)
    Whatsapp::BillingAlertMailer.alert(kind: kind, health: health, status: status, failures: failures, recipients: recipients)
                                .deliver_now
  end

  def reminder_every
    hours = ENV.fetch('WHATSAPP_ALERT_REMINDER_HOURS', DEFAULT_REMINDER_HOURS).to_f
    (hours.positive? ? hours : DEFAULT_REMINDER_HOURS).hours
  end

  def recipients
    @recipients ||= {
      to: ENV.fetch('WHATSAPP_ALERT_TO', '').split(',').map(&:strip).compact_blank.uniq,
      cc: ENV.fetch('WHATSAPP_ALERT_CC', '').split(',').map(&:strip).compact_blank.uniq
    }
  end

  def key(inbox)
    "whatsapp_billing_alert:#{inbox.id}"
  end

  def load_state(inbox)
    raw = Redis::Alfred.get(key(inbox))
    raw.present? ? JSON.parse(raw) : nil
  end

  def save_state(inbox, since, cursor)
    state = { 'since' => since, 'last_email_at' => Time.current.iso8601(3), 'cursor' => cursor.iso8601(3) }
    Redis::Alfred.set(key(inbox), state.to_json, ex: STATE_TTL.to_i)
  end
end
