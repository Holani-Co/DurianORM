class Reports::GoogleReviewsCsv
  def initialize(account:, since:, till:, inbox: nil)
    @account = account
    @since = since
    @till = till
    @inbox = inbox
  end

  # One full calendar month (the monthly email, and a month picked on the
  # Reviews page) keeps the client's agreed one-month layout. Any other range
  # (e.g. Apr–Nov) uses the client's month-wise tracker layout: one row per
  # store (COCO then FOFO) and, for every month, the store's Google rating and
  # total number of reviews at the end of that month. (A range used to reuse
  # the one-month layout, headed "Month of April" for an April–November file.)
  def generate
    single_month? ? month_report : month_wise_report
  end

  private

  attr_reader :account, :since, :till, :inbox

  def single_month?
    since == since.beginning_of_month && till == since.end_of_month
  end

  def month_report
    CSV.generate do |csv|
      Reports::GoogleReviewStores::TYPES.each_with_index do |type, index|
        csv << [] if index.positive?
        csv << ["#{type} - Google Reviews Month of #{since.strftime('%B - %Y')}"]
        csv << ['Type', 'Showroom', 'Ratings', 'Reviews', 'Grand Total']
        Reports::GoogleReviewStores.for_type(type).each do |store|
          stat = stats[store[:label]]
          csv << [type, store[:name], stat&.average_rating, counts[store[:label]], stat&.total_review_count]
        end
      end
    end
  end

  def month_wise_report
    CSV.generate do |csv|
      csv << ['COCO/FOFO', 'Store', *month_ends.flat_map { |day| [day.strftime("%b'%y"), nil] }]
      csv << [nil, nil, *month_ends.flat_map { ['Google Ratings', 'No. of reviews'] }]
      Reports::GoogleReviewStores::TYPES.reverse_each do |type|
        Reports::GoogleReviewStores.for_type(type).each do |store|
          csv << [type, store[:name], *month_ends.flat_map { |day| standing(store[:label], day) }]
        end
      end
    end
  end

  # The last day of each month in the range; the current month ends today.
  def month_ends
    @month_ends ||= (since.beginning_of_month..till).map(&:end_of_month).uniq.map { |day| [day, Date.current].min }
  end

  # Google's rating and review total for a store as they stood at the end of a
  # day. Google gives only today's figures (google_review_store_stats), so an
  # earlier month is worked back from them by taking out the reviews posted
  # after it — every review since May 2026 is held here.
  def standing(label, day)
    stat = stats[label]
    return [nil, nil] if stat.nil? || stat.total_review_count.to_i.zero? || stat.average_rating.nil?

    later = reviews_by_store[label].select { |review| review[:on] > day }
    total = stat.total_review_count - later.size
    return [nil, nil] unless total.positive?

    [rating_before(stat, later, total), total]
  end

  def rating_before(stat, later_reviews, total)
    star_sum = (stat.average_rating * stat.total_review_count) - later_reviews.sum { |review| review[:stars] }
    (star_sum / total).round(1).clamp(1, 5)
  end

  # Every dated review, by store. Review dates come from Google; they are parsed
  # in Ruby so one malformed legacy value cannot abort the whole report.
  def reviews_by_store
    @reviews_by_store ||= Hash.new { |hash, key| hash[key] = [] }.tap do |by_store|
      conversations.find_each do |conversation|
        attrs = conversation.additional_attributes || {}
        posted_on = safe_time(attrs['review_created_at'])&.to_date
        next if posted_on.nil?

        by_store[store_label(attrs['location'])] << { on: posted_on, stars: attrs['stars'].to_i.clamp(0, 5) }
      end
    end
  end

  def counts
    @counts ||= Hash.new(0).merge(
      reviews_by_store.transform_values { |reviews| reviews.count { |review| review[:on].between?(since, till) } }
    )
  end

  def conversations
    (inbox ? inbox.conversations : account.conversations)
      .where("additional_attributes ->> 'type' = 'google_review'")
  end

  def stats
    @stats ||= account.google_review_store_stats.index_by(&:store_label)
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
