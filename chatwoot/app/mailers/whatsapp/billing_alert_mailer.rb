# Durian — the WhatsApp "messages are not going" alert (Whatsapp::BillingAlertJob): the reason in plain words,
# the Pay Now link for a payment block, and every failed message (latest in the email, all of them attached).
# kind: :started | :reminder | :resolved; status[:since] is when the number stopped sending.
class Whatsapp::BillingAlertMailer < ApplicationMailer
  TZ = Whatsapp::BillingHealth::TZ
  TABLE_ROWS = 25

  def alert(kind:, health:, status:, failures:, recipients:)
    return unless smtp_config_set_or_development?

    code = (status[:code] || failures.last&.dig(:code)).to_s
    @vars = base_vars(kind, health, status).merge(reason_vars(code, health)).merge(failure_vars(failures))
    attach_failures(failures, health) if failures.any?
    send_mail_with_liquid(to: recipients[:to], cc: recipients[:cc], subject: subject(kind, failures.size))
  end

  private

  def base_vars(kind, health, status)
    { 'kind' => kind.to_s, 'number' => pretty_number(health.phone), 'inbox' => health.inbox.name,
      'since' => time(status[:since]), 'now' => time(Time.current),
      'settings_link' => "#{ENV.fetch('FRONTEND_URL', '')}/app/accounts/#{health.inbox.account_id}/settings/whatsapp-billing" }
  end

  def reason_vars(code, health)
    reason, meaning, fix = Whatsapp::BillingErrors::BLOCKING[code]
    payment = code == '131042'
    { 'reason' => reason, 'code' => code, 'meaning' => meaning, 'fix' => fix, 'payment' => payment,
      'pay_link' => (health.pay_link if payment) }
  end

  def failure_vars(failures)
    groups = failures.group_by { |f| f[:what].to_s.sub(/\AReply by .*/, 'Replies by agents') }
    { 'count' => failures.size, 'more' => [failures.size - TABLE_ROWS, 0].max,
      'groups' => groups.map { |what, list| { 'what' => what, 'count' => list.size } }.sort_by { |g| -g['count'] },
      'rows' => failures.last(TABLE_ROWS).reverse.map { |f| row(f) } }
  end

  def subject(kind, count)
    where = "WhatsApp #{@vars['number']} (#{@vars['inbox']})"
    case kind
    when :started then "URGENT: messages NOT going from #{where} - #{@vars['reason']}"
    when :reminder then "STILL NOT GOING: #{where} - #{count} more message(s) failed - #{@vars['reason']}"
    else "Resolved: #{where} is sending messages again"
    end
  end

  def row(failure)
    { 'time' => time(failure[:at]), 'customer' => failure[:customer].presence || '-', 'phone' => failure[:phone].to_s,
      'what' => failure[:what], 'conversation' => failure[:conversation], 'link' => failure[:link] }
  end

  def attach_failures(failures, health)
    stamp = Time.current.in_time_zone(TZ).strftime('%Y%m%d-%H%M')
    attachments["whatsapp-failed-#{health.phone.to_s.delete('+')}-#{stamp}.xlsx"] = {
      mime_type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', content: failures_xlsx(failures)
    }
  end

  def failures_xlsx(failures)
    package = Axlsx::Package.new
    package.workbook.add_worksheet(name: 'Failed messages') do |sheet|
      sheet.add_row ['Time (IST)', 'Reason', 'Error code', 'What failed', 'Customer', 'Phone', 'Conversation', 'Link']
      failures.each do |f|
        sheet.add_row [time(f[:at]), f[:reason], f[:code], f[:what], f[:customer], f[:phone], f[:conversation], f[:link]],
                      types: [nil, nil, :string, nil, nil, :string, nil, nil]
      end
      sheet.column_widths(18, 34, 10, 34, 24, 16, 12, 60)
    end
    package.to_stream.read
  end

  def pretty_number(phone)
    digits = phone.to_s.delete('^0-9')
    digits.length == 12 && digits.start_with?('91') ? "+91 #{digits[2, 5]} #{digits[7, 5]}" : phone.to_s
  end

  def time(value)
    return if value.blank?

    (value.is_a?(String) ? Time.zone.parse(value) : value).in_time_zone(TZ).strftime('%d %b %Y, %I:%M %p IST')
  end

  def liquid_locals
    super.merge(@vars)
  end
end
