class Reports::GoogleReviewsCsv
  def initialize(account:, since:, till:, inbox: nil)
    @account = account
    @since = since
    @till = till
    @inbox = inbox
  end

  # One full calendar month (the monthly email, and a month picked on the
  # Reviews page) keeps the client's agreed one-month layout. Any other range
  # (e.g. Apr–Nov) is titled with its real dates and adds a Reviews column per
  # month plus the period's average rating — it used to reuse the one-month
  # layout and was headed "Month of April" for an April–November download.
  def generate
    CSV.generate do |csv|
      Reports::GoogleReviewStores::TYPES.each_with_index do |type, index|
        csv << [] if index.positive?
        single_month? ? month_block(csv, type) : range_block(csv, type)
      end
    end
  end

  private

  attr_reader :account, :since, :till, :inbox

  def single_month?
    since == since.beginning_of_month && till == since.end_of_month
  end

  def month_block(csv, type)
    csv << ["#{type} - Google Reviews Month of #{since.strftime('%B - %Y')}"]
    csv << ['Type', 'Showroom', 'Ratings', 'Reviews', 'Grand Total']
    Reports::GoogleReviewStores.for_type(type).each do |store|
      stat = stats[store[:label]]
      csv << [type, store[:name], stat&.average_rating, counts[store[:label]], stat&.total_review_count]
    end
  end

  def range_block(csv, type)
    csv << ["#{type} - Google Reviews #{since.strftime('%-d %b %Y')} to #{till.strftime('%-d %b %Y')}"]
    csv << ['Type', 'Showroom', 'Google Rating (all-time)', 'Avg Rating (this period)',
            *months.map { |m| m.strftime('%b %Y') }, 'Reviews (this period)', 'Google Total (all-time)']
    Reports::GoogleReviewStores.for_type(type).each do |store|
      label = store[:label]
      stat = stats[label]
      csv << [type, store[:name], stat&.average_rating, period_average(label),
              *months.map { |m| by_month[[label, m]] }, counts[label], stat&.total_review_count]
    end
  end

  def months
    @months ||= (since.beginning_of_month..till).map(&:beginning_of_month).uniq
  end

  def conversations
    (inbox ? inbox.conversations : account.conversations)
      .where("additional_attributes ->> 'type' = 'google_review'")
  end

  def stats
    @stats ||= account.google_review_store_stats.index_by(&:store_label)
  end

  def counts
    tally
    @counts
  end

  def by_month
    tally
    @by_month
  end

  def period_average(label)
    tally
    stars = @stars[label]
    stars.present? ? (stars.sum.to_f / stars.size).round(1) : nil
  end

  # Review dates come from Google. Parse in Ruby so one malformed legacy value
  # cannot abort the whole report through a database cast.
  def tally
    return if defined?(@counts)

    @counts = Hash.new(0)
    @by_month = Hash.new(0)
    @stars = Hash.new { |hash, key| hash[key] = [] }
    conversations.find_each { |conversation| count_review(conversation.additional_attributes || {}) }
  end

  def count_review(attrs)
    posted_on = safe_time(attrs['review_created_at'])&.to_date
    return unless posted_on&.between?(since, till)

    label = store_label(attrs['location'])
    @counts[label] += 1
    @by_month[[label, posted_on.beginning_of_month]] += 1
    stars = attrs['stars'].to_i
    @stars[label] << stars if stars.between?(1, 5)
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
