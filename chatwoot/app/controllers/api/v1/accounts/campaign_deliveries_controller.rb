class Api::V1::Accounts::CampaignDeliveriesController < Api::V1::Accounts::BaseController
  RESULTS_PER_PAGE = 100

  before_action :check_authorization
  before_action :campaign

  def index
    deliveries = @campaign.campaign_deliveries.includes(:contact).latest_first
    deliveries = deliveries.where(status: params[:status]) if params[:status].present?
    deliveries = deliveries.where(reply_button: params[:button]) if params[:button].present?
    deliveries = search(deliveries) if params[:q].present?

    @campaign_deliveries = deliveries.page(params[:page]).per(RESULTS_PER_PAGE)
    @button_counts = button_counts
  end

  def export
    send_data delivery_csv,
              filename: "whatsapp-campaign-#{@campaign.display_id}-deliveries-#{Date.current}.csv",
              type: 'text/csv'
    # Durian OS's data export log (ISS-601): who took the file, never its rows.
    DurianOs::DataExports.log do
      { user: Current.user, what: 'WhatsApp campaign deliveries', data_class: 'customers_money',
        file_name: "whatsapp-campaign-#{@campaign.display_id}-deliveries-#{Date.current}.csv",
        rows: @campaign.campaign_deliveries.count, filters: { campaign: "##{@campaign.display_id} #{@campaign.title}" } }
    end
  end

  private

  def campaign
    @campaign = Current.account.campaigns.find_by!(display_id: params[:campaign_id])
  end

  # Every quick-reply button of the campaign with how many recipients tapped
  # it (zero included), then any other recorded button, most-tapped first.
  def button_counts
    tapped = @campaign.campaign_deliveries.where.not(reply_button: nil).group(:reply_button).count
    labels = @campaign.quick_reply_buttons
    (labels.map { |label| { button: label, count: tapped.fetch(label, 0) } } +
     tapped.except(*labels).sort_by { |_, count| -count }.map { |label, count| { button: label, count: count } })
  end

  def search(deliveries)
    query = "%#{ActiveRecord::Base.sanitize_sql_like(params[:q].strip)}%"
    deliveries.left_joins(:contact).where(
      'contacts.name ILIKE :query OR campaign_deliveries.phone_number ILIKE :query OR ' \
      'campaign_deliveries.skip_reason ILIKE :query OR campaign_deliveries.error_message ILIKE :query',
      query: query
    )
  end

  REPORT_TIME_ZONE = 'Asia/Kolkata'.freeze

  def delivery_csv
    CSV.generate do |csv|
      csv << ['Contact', 'Phone number', 'Status', 'Skip reason', 'Attempts', 'Queued at', 'Sent at',
              'Delivered at', 'Read at', 'Replied at', 'Button tapped', 'Button tapped at', 'Failed at',
              'Error code', 'Error message']
      @campaign.campaign_deliveries.includes(:contact).find_each do |delivery|
        csv << delivery_row(delivery).map { |value| safe_csv_cell(value) }
      end
    end
  end

  def delivery_row(delivery)
    [
      delivery.contact.name, delivery.phone_number, delivery.status, delivery.skip_reason, delivery.attempt_count,
      format_time(delivery.queued_at), format_time(delivery.sent_at), format_time(delivery.delivered_at),
      format_time(delivery.read_at), format_time(delivery.replied_at), delivery.reply_button,
      format_time(delivery.reply_button_at), format_time(delivery.failed_at),
      delivery.error_code, delivery.error_message
    ]
  end

  def format_time(time)
    time&.in_time_zone(REPORT_TIME_ZONE)&.strftime('%d %b %Y, %I:%M %p')
  end

  def safe_csv_cell(value)
    string = value.to_s
    string.match?(/\A[=+\-@]/) ? "'#{string}" : value
  end
end
