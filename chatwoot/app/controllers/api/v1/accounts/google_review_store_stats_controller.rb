class Api::V1::Accounts::GoogleReviewStoreStatsController < Api::V1::Accounts::BaseController
  LISTING_FIELDS = %i[vertical store_type store_name].freeze

  # Upsert one Google listing's current figures. Found by the listing's Google
  # id when the poller sends it, so a renamed listing keeps one row (ISS-830:
  # Shillong); also records this month's snapshot.
  def create
    stat = find_stat
    stat.assign_attributes(store_label: params[:store_label], title: params[:title],
                           average_rating: params[:average_rating], total_review_count: params[:total_review_count].to_i)
    stat.assign_attributes(params.permit(:location_id, *LISTING_FIELDS).to_h.compact_blank)
    stat.save!
    record_month(stat)
    render json: { id: stat.id }
  rescue ActiveRecord::RecordInvalid => e
    render json: { error: e.message }, status: :unprocessable_entity
  end

  private

  def stats
    Current.account.google_review_store_stats
  end

  def find_stat
    by_label = stats.find_by(store_label: params[:store_label])
    return by_label || stats.new if params[:location_id].blank?

    by_location = stats.find_by(location_id: params[:location_id])
    return by_label || stats.new(location_id: params[:location_id]) if by_location.nil?

    # Renamed listing: its new label may already sit on a stale row — drop it.
    by_label.destroy! if by_label && by_label.id != by_location.id
    by_location
  end

  def record_month(stat)
    return if stat.location_id.blank?

    month = Time.current.in_time_zone('Asia/Kolkata').to_date.beginning_of_month
    snapshot = Current.account.google_review_monthly_stats.find_or_initialize_by(location_id: stat.location_id, month: month)
    snapshot.update!(average_rating: stat.average_rating, total_review_count: stat.total_review_count)
  end
end
