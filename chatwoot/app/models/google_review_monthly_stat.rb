# Google's own figures (average rating, total reviews) for one listing, as they
# stood at the end of a month — the last update of the month wins. The showroom
# report reads past months from here instead of working them back from today's
# figures, which fails once Google removes reviews (ISS-830, Banaswadi).
class GoogleReviewMonthlyStat < ApplicationRecord
  belongs_to :account
  validates :location_id, :month, presence: true
  validates :month, uniqueness: { scope: [:account_id, :location_id] }
end
