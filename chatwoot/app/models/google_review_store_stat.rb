# Google's current figures for one Google Business listing, pushed by the
# reviews poller each cycle. location_id is Google's own id for the listing
# (stable across renames); vertical / store_type / store_name say what the
# listing is in the Master ORM Store List (store_type "Not in store list" when
# it matches no store).
class GoogleReviewStoreStat < ApplicationRecord
  belongs_to :account
  validates :store_label, presence: true, uniqueness: { scope: :account_id }
end
