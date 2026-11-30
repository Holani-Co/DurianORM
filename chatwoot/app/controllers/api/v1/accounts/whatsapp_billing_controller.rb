# Durian — Settings → WhatsApp Billing (administrators): per WhatsApp number, whether it is sending or blocked
# (and why, with Meta's Pay Now link), Meta's spend figures, failures per day by reason, and who gets the alert
# email (Whatsapp::BillingAlertJob). Meta does not give our token the remaining balance, so it is not shown.
class Api::V1::Accounts::WhatsappBillingController < Api::V1::Accounts::BaseController
  before_action :check_admin_authorization

  def show
    render json: {
      numbers: Whatsapp::BillingHealth.inboxes(Current.account).map { |inbox| number(Whatsapp::BillingHealth.new(inbox)) },
      alert_to: env_list('WHATSAPP_ALERT_TO'),
      alert_cc: env_list('WHATSAPP_ALERT_CC')
    }
  end

  private

  def number(health)
    status = health.status
    reason = Whatsapp::BillingErrors::BLOCKING[status[:code].to_s]
    {
      inbox_id: health.inbox.id, inbox_name: health.inbox.name, phone: health.phone,
      blocked: status[:blocked], code: status[:code], reason: reason&.first, meaning: reason&.second, fix: reason&.third,
      since: status[:since], last_failure_at: status[:last_failure_at], last_delivered_at: status[:last_delivered_at],
      pay_link: health.pay_link, spend: health.spend, failures_by_day: health.failures_by_day
    }
  end

  def env_list(name)
    ENV.fetch(name, '').split(',').map(&:strip).compact_blank
  end

  def check_admin_authorization
    raise Pundit::NotAuthorizedError unless Current.account_user&.administrator?
  end
end
