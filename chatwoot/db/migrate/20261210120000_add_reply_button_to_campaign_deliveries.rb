class AddReplyButtonToCampaignDeliveries < ActiveRecord::Migration[7.1]
  def change
    add_column :campaign_deliveries, :reply_button, :string
    add_column :campaign_deliveries, :reply_button_at, :datetime
    add_index :campaign_deliveries, [:campaign_id, :reply_button], name: 'idx_campaign_deliveries_reply_button'
  end
end
