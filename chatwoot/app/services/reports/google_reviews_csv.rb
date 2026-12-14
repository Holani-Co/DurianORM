# The Google Reviews showroom report (CSV download and monthly email).
#
# Rows are EVERY Google Business listing the reviews poller sees — the source
# the reviews come from — kept current each poll (ISS-830: a fixed 55-store list
# from September left out Bharuch, Bhilai, Gorakhpur, Prayagraj Civil Lines and
# 26 more, and lost Shillong when Google renamed it). Each listing is grouped by
# what it is in the Master ORM Store List (the poller matches it): furniture
# COCO, FOFO, Dealer, Store, then FHC and Doors, then listings that match no store.
# Reviews are tied to a listing by Google's own listing id (in each review's
# path), so a rename keeps the store's history.
class Reports::GoogleReviewsCsv
  TYPE_ORDER = ['COCO', 'FOFO', 'Dealer', 'Store', 'Unclassified', 'Not in store list'].freeze
  VERTICAL_ORDER = %w[furniture fhc doors other].freeze
  VERTICAL_NAMES = { 'fhc' => 'FHC', 'doors' => 'Doors', 'other' => 'Other' }.freeze
  LOCATION_IN_PATH = %r{locations/(\d+)}

  # layout: :month forces the one-month layout for part of a month (the daily
  # email: 1st of the month to yesterday).
  def initialize(account:, since:, till:, inbox: nil, layout: nil)
    @account = account
    @since = since
    @till = till
    @inbox = inbox
    @layout = layout
  end

  # One full calendar month (the monthly email, a month picked on the Reviews
  # page) keeps the one-month layout; any other range uses the client's
  # month-wise tracker layout (rating + total reviews at each month end).
  def generate
    single_month? || layout == :month ? month_report : month_wise_report
  end

  private

  attr_reader :account, :since, :till, :inbox, :layout

  def single_month?
    since == since.beginning_of_month && till == since.end_of_month
  end

  def month_report
    CSV.generate do |csv|
      groups.each_with_index do |(group, rows), index|
        csv << [] if index.positive?
        csv << ["#{group} - Google Reviews Month of #{since.strftime('%B - %Y')}#{part_of_month}"]
        csv << ['Type', 'Showroom', 'Ratings', 'Reviews', 'Grand Total']
        rows.each do |stat|
          csv << [group, name_of(stat), stat.average_rating, counts[key_of(stat)], stat.total_review_count]
        end
      end
      notes.each { |line| csv << [line] }
    end
  end

  def month_wise_report
    CSV.generate do |csv|
      csv << ['Type', 'Store', *month_ends.flat_map { |day| [day.strftime("%b'%y"), nil] }]
      csv << [nil, nil, *month_ends.flat_map { ['Google Ratings', 'No. of reviews'] }]
      groups.each do |group, rows|
        rows.each { |stat| csv << [group, name_of(stat), *month_ends.flat_map { |day| standing(stat, day) }] }
      end
      notes.each { |line| csv << [line] }
    end
  end

  # " (1–13 Dec)" when the month-layout report covers only part of the month.
  def part_of_month
    single_month? ? '' : " (#{since.day}–#{till.day} #{till.strftime('%b')})"
  end

  # [[group label, [stat, ...]], ...] in report order, stores A–Z inside a group.
  def groups
    @groups ||= listings.group_by { |stat| [vertical_of(stat), type_of(stat)] }
                        .sort_by { |(vertical, type), _| group_rank(vertical, type) }
                        .map { |(vertical, type), rows| [group_label(vertical, type), rows.sort_by { |s| name_of(s).downcase }] }
  end

  def group_rank(vertical, type)
    [VERTICAL_ORDER.index(vertical) || VERTICAL_ORDER.size, TYPE_ORDER.index(type) || TYPE_ORDER.size]
  end

  def group_label(vertical, type)
    VERTICAL_NAMES[vertical] ? "#{VERTICAL_NAMES[vertical]} - #{type}" : type
  end

  # Every Google listing. Rows the poller has tied to a Google id are the live
  # listings; before its first such update, every row is shown.
  def listings
    @listings ||= begin
      all = account.google_review_store_stats.to_a
      with_id = all.select { |stat| stat.location_id.present? }
      with_id.presence || all
    end
  end

  def vertical_of(stat)
    stat.vertical.presence || 'furniture'
  end

  def type_of(stat)
    stat.store_type.presence || 'Not in store list'
  end

  def name_of(stat)
    stat.store_name.presence || stat.title.to_s.sub(/\A\s*durian\s+furniture\s*-\s*/i, '').presence || stat.store_label
  end

  def key_of(stat)
    stat.location_id.presence || stat.store_label
  end

  # The last day of each month in the range; the current month ends today.
  def month_ends
    @month_ends ||= (since.beginning_of_month..till).map(&:end_of_month).uniq.map { |day| [day, Date.current].min }
  end

  # [rating, total reviews] for a listing at the end of a day. A recorded
  # month-end figure wins; otherwise it is worked back from Google's current
  # figures by taking out the reviews posted after that day. Before a store's
  # first review → 0 reviews. When Google now counts fewer reviews than Durian
  # received (it removed some), earlier months can't be worked back → blank,
  # explained in the notes.
  def standing(stat, day)
    return [stat.average_rating, stat.total_review_count] if day >= Date.current

    snap = snapshots[[stat.location_id, day.beginning_of_month]]
    snap ? [snap.average_rating, snap.total_review_count] : worked_back(stat, day)
  end

  def worked_back(stat, day)
    later = reviews_of(stat).select { |review| review[:on] > day }
    total = stat.total_review_count.to_i - later.size
    return [rating_before(stat, later, total), total] if total.positive?

    removed?(stat) ? [nil, nil] : [nil, 0]
  end

  def rating_before(stat, later_reviews, total)
    return nil if stat.average_rating.nil?

    star_sum = (stat.average_rating * stat.total_review_count) - later_reviews.sum { |review| review[:stars] }
    (star_sum / total).round(1).clamp(1, 5)
  end

  def removed?(stat)
    reviews_of(stat).size > stat.total_review_count.to_i
  end

  def notes
    removed = listings.select { |stat| removed?(stat) }
    return [] if removed.empty?

    [nil, 'Note: Google now counts fewer reviews than Durian received for these stores (Google removed some), ' \
          'so months that cannot be worked back are left blank. From December 2026 each month-end figure is recorded as it happens.',
     *removed.map { |stat| "#{name_of(stat)}: Google #{stat.total_review_count}, received #{reviews_of(stat).size}" }]
  end

  def snapshots
    @snapshots ||= account.google_review_monthly_stats.index_by { |snap| [snap.location_id, snap.month] }
  end

  def reviews_of(stat)
    reviews_by_listing[key_of(stat)] || []
  end

  # Every dated review, by Google listing id (from its review path), else by the
  # listing whose title it carries. Dates come from Google; parsed in Ruby so one
  # malformed legacy value cannot abort the report.
  def reviews_by_listing
    @reviews_by_listing ||= Hash.new { |hash, key| hash[key] = [] }.tap do |by_listing|
      conversations.find_each do |conversation|
        attrs = conversation.additional_attributes || {}
        posted_on = safe_time(attrs['review_created_at'])&.to_date
        next if posted_on.nil?

        by_listing[listing_key(conversation, attrs)] << { on: posted_on, stars: attrs['stars'].to_i.clamp(0, 5) }
      end
    end
  end

  def listing_key(conversation, attrs)
    location = conversation.custom_attributes.to_h['review_path'].to_s[LOCATION_IN_PATH, 1]
    return location if location.present? && listing_ids.include?(location)

    label = store_label(attrs['location'])
    labels_to_keys[label] || label
  end

  def listing_ids
    @listing_ids ||= listings.filter_map(&:location_id).to_set
  end

  def labels_to_keys
    @labels_to_keys ||= listings.to_h { |stat| [stat.store_label, key_of(stat)] }
  end

  def counts
    @counts ||= Hash.new(0).merge(
      reviews_by_listing.transform_values { |reviews| reviews.count { |review| review[:on].between?(since, till) } }
    )
  end

  def conversations
    (inbox ? inbox.conversations : account.conversations)
      .where("additional_attributes ->> 'type' = 'google_review'")
  end

  def store_label(location)
    slug = location.to_s.downcase.gsub(/[^a-z0-9]+/, '-').gsub(/\A-|-\z/, '')
    "store-#{slug}"
  end

  def safe_time(value)
    Time.zone.parse(value.to_s)
  rescue ArgumentError, TypeError
    nil
  end
end
