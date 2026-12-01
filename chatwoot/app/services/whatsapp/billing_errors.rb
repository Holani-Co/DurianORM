# Durian — WhatsApp Cloud API error codes as people read them (Whatsapp::BillingHealth, the alert email and
# Settings → WhatsApp Billing). BLOCKING errors stop the whole number and raise the alert; ROUTINE ones are
# everyday per-customer failures that are only counted.
module Whatsapp::BillingErrors
  # Errors that stop the whole number (not one customer): code => [reason, what it means, how to fix].
  BLOCKING = {
    '131042' => ['Business payment eligibility issue',
                 'The WhatsApp Business account has an unpaid Meta bill (or no valid payment method), so Meta has stopped ' \
                 'template messages from this number (CRM follow-ups, lead nurture, campaigns, automatic messages). ' \
                 'Replies to customers who wrote in the last 24 hours may still go.',
                 'Pay the outstanding amount in Meta Business → Billing Hub using the Pay Now link.'],
    '131031' => ['WhatsApp Business account locked',
                 'Meta has locked this WhatsApp Business account (policy or verification), so nothing can be sent.',
                 'Open WhatsApp Manager → Account quality and follow Meta\'s steps or appeal.'],
    '368' => ['Number temporarily blocked for policy violations',
              'Meta has temporarily blocked this number from sending because of policy violations.',
              'Open WhatsApp Manager → Account quality to see the violation and the block period.'],
    '131048' => ['Spam rate limit reached',
                 'Meta is restricting how many messages this number can send because too many people blocked or reported it.',
                 'Pause marketing sends and check the number\'s quality in WhatsApp Manager.'],
    '131057' => ['WhatsApp Business account in maintenance',
                 'The WhatsApp Business account is in maintenance mode, so messages cannot be sent for now.',
                 'Wait for Meta to finish; if it lasts, raise it with Meta support.'],
    '133010' => ['Phone number not registered',
                 'The number is not registered on the WhatsApp Cloud API any more, so nothing can be sent.',
                 'Re-register the number in WhatsApp Manager (or ask the ORM team).'],
    '131045' => ['Phone number not registered',
                 'The number\'s registration (certificate) is not valid, so nothing can be sent.',
                 'Re-register the number in WhatsApp Manager (or ask the ORM team).'],
    '190' => ['WhatsApp access token expired',
              'The access token ORM uses for this number no longer works, so ORM cannot send anything.',
              'Renew the System User token and update the inbox settings (ask the ORM team).'],
    '10' => ['WhatsApp permission missing',
             'ORM\'s Meta app has lost permission to send from this number.',
             'Re-grant the app\'s WhatsApp permissions in Meta Business settings (ask the ORM team).']
  }.freeze

  # Everyday, per-customer failures — counted on the screen, never alerted.
  ROUTINE = {
    '131049' => 'Meta marketing limit for this customer',
    '131026' => 'Customer cannot receive WhatsApp',
    '131047' => 'Outside the 24-hour reply window',
    '130472' => 'Held back by a Meta experiment',
    '131050' => 'Customer stopped marketing messages',
    '131053' => 'Media could not be uploaded',
    '131000' => 'Meta error (unknown)',
    '131016' => 'Meta service unavailable',
    '130429' => 'Sending too fast (rate limit)'
  }.freeze

  def self.code_of(error_text)
    text = error_text.to_s
    return Regexp.last_match(1) if text =~ /\A(\d+):/ || text =~ /\(#(\d+)\)/
    return '190' if text.match?(/access token/i)

    nil
  end

  def self.reason_for(code, fallback = nil)
    BLOCKING.dig(code.to_s, 0) || ROUTINE[code.to_s] || (code.to_s.start_with?('132') ? 'Template problem' : nil) ||
      fallback.presence || "Error #{code}"
  end
end
