# Durian — closes the WhatsApp chats CRM automation opened for a new deal when
# the customer never replied (ISS-944: 2,148 such FB Campaign chats were open).
# Runs hourly (config/schedule.yml), a few hundred at a time. A later reply
# reopens the chat, and the deal's scheduled messages still go out.
#
# Off until CRM_CHAT_AUTO_RESOLVE_CAMPAIGNS names the campaigns (Zoho lead
# sources, comma-separated), e.g. "FB Campaign Form", or is "*" for every chat
# a CRM automation wrote in (any lead source, nurture-only chats too).
class Conversations::ResolveCampaignChatsJob < ApplicationJob
  queue_as :scheduled_jobs

  ACCOUNT_ID = ENV.fetch('ORM_ACCOUNT_ID', '1').to_i
  BATCH = 300

  def perform
    return if campaigns.empty?

    account = Account.find_by(id: ACCOUNT_ID)
    return unless account

    Current.user = account.users.find_by(name: 'DurianAI') # shown as "marked resolved by DurianAI"
    chats = Reports::CampaignChats.resolvable(account: account, campaigns: campaigns, inbox_ids: inbox_ids,
                                              before: hours.hours.ago, limit: BATCH)
    chats.each { |conversation| close(conversation) }
  end

  private

  def close(conversation)
    conversation.messages.create!(
      account_id: conversation.account_id, inbox_id: conversation.inbox_id, sender: Current.user,
      message_type: :outgoing, private: true,
      content: "🤖 Auto-resolved — the CRM automation messaged this customer and they didn't reply in #{hours} hours. " \
               'It reopens automatically if they write.'
    )
    conversation.update!(
      status: :resolved,
      additional_attributes: (conversation.additional_attributes || {})
        .merge(Reports::CampaignChats::AUTO_RESOLVED_AT => Time.current.iso8601)
    )
  end

  def campaigns
    list('CRM_CHAT_AUTO_RESOLVE_CAMPAIGNS', '')
  end

  # WhatsApp Furniture by default.
  def inbox_ids
    list('CRM_CHAT_AUTO_RESOLVE_INBOXES', '29').map(&:to_i)
  end

  def hours
    ENV.fetch('CRM_CHAT_AUTO_RESOLVE_AFTER_HOURS', '24').to_i
  end

  def list(name, default)
    ENV.fetch(name, default).split(',').map(&:strip).compact_blank
  end
end
