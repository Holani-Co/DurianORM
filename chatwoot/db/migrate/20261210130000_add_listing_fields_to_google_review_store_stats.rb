class AddListingFieldsToGoogleReviewStoreStats < ActiveRecord::Migration[7.1]
  def change
    add_column :google_review_store_stats, :location_id, :string
    add_column :google_review_store_stats, :vertical, :string
    add_column :google_review_store_stats, :store_type, :string
    add_column :google_review_store_stats, :store_name, :string
    add_index :google_review_store_stats, [:account_id, :location_id], unique: true,
                                                                       where: 'location_id IS NOT NULL',
                                                                       name: 'idx_google_review_store_stats_location'

    create_table :google_review_monthly_stats do |t|
      t.references :account, null: false, index: true
      t.string :location_id, null: false
      t.date :month, null: false
      t.decimal :average_rating, precision: 2, scale: 1
      t.integer :total_review_count, null: false, default: 0
      t.timestamps
    end
    add_index :google_review_monthly_stats, [:account_id, :location_id, :month], unique: true,
                                                                                 name: 'idx_google_review_monthly_stats_unique'
  end
end
