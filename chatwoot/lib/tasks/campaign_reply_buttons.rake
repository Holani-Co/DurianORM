# Fills in which quick-reply button each recipient of a past WhatsApp campaign
# tapped, from their replies: the first reply within the attribution window that
# is exactly one of the campaign's button labels. Only empty reply_button values
# are written; nothing else changes. Taps recorded live by
# Whatsapp::CampaignButtonReplyService are left as they are.
#
#   bundle exec rake 'campaigns:backfill_reply_buttons[26]'      # campaign id
namespace :campaigns do
  desc 'Record the quick-reply button each recipient tapped, from their past replies'
  task :backfill_reply_buttons, [:campaign_id] => :environment do |_task, args|
    campaign = Campaign.find(args[:campaign_id])
    labels = campaign.quick_reply_buttons.index_by { |label| Whatsapp::CampaignButtonReplyService.normalize(label) }
    abort "Campaign #{campaign.id} has no quick-reply buttons" if labels.empty?

    window = Whatsapp::CampaignReplyAttributionService::ATTRIBUTION_WINDOW
    filled = 0
    campaign.campaign_deliveries.where(reply_button: nil).where.not(sent_at: nil).find_each do |delivery|
      conversations = Conversation.where(inbox_id: campaign.inbox_id, contact_id: delivery.contact_id)
      tap = Message.incoming.where(conversation_id: conversations.select(:id))
                   .where(created_at: delivery.sent_at..(delivery.sent_at + window))
                   .order(:created_at)
                   .find { |message| labels.key?(Whatsapp::CampaignButtonReplyService.normalize(message.content)) }
      next if tap.blank?

      label = labels[Whatsapp::CampaignButtonReplyService.normalize(tap.content)]
      delivery.update!(reply_button: label, reply_button_at: tap.created_at)
      filled += 1
    end
    counts = campaign.campaign_deliveries.where.not(reply_button: nil).group(:reply_button).count
    puts "Campaign #{campaign.id} (#{campaign.title}): #{filled} tap(s) filled in. Now: #{counts.inspect}"
  end
end
