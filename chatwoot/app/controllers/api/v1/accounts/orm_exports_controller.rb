# Durian — downloadable CSV / Excel exports for the ORM reports section.
#
# Each action streams a CSV for the selected date range. Deals use the client's
# Zoho CRM "Deals" import column layout so the file drops straight into Zoho;
# tickets / EMI / overview use their own sensible columns. Reviews are excluded
# — they already have their own report (reviews_reports_controller).
class Api::V1::Accounts::OrmExportsController < Api::V1::Accounts::BaseController
  before_action :check_authorization

  # Zoho CRM Deals import layout (order matters — mirrors the client's template).
  DEAL_HEADERS = ['Created Time', 'Deal Owner', 'Deal Name', 'Deal No', 'Business Verticals',
                  'Product Category', 'Enquiry Source', 'Sub Source', 'Integration Source',
                  'City', 'Email', 'Mobile', 'Sales Person Name (Sales Person)', 'Stage',
                  'Remarks', 'Zip Code New', 'Description'].freeze
  # Per-deal vertical label the bridge tags → Zoho "Business Verticals" value.
  VERTICAL_LABELS = { 'deal-doors' => 'Doors', 'deal-fhc' => 'Full Home',
                      'deal-bulk' => 'Project', 'deal-product' => 'Furniture',
                      'deal-franchise' => 'Dealership / Franchise' }.freeze
  CHANNEL_SOURCE = { 'Channel::Instagram' => 'Instagram', 'Channel::FacebookPage' => 'Facebook',
                     'Channel::Email' => 'Email', 'Channel::Api' => 'API',
                     'Channel::Whatsapp' => 'WhatsApp', 'Channel::WebWidget' => 'Live chat' }.freeze
  DEAL_STAGE = 'Qualified Deal (Please Select This )'.freeze

  def deals
    rows = tagged_conversations('deal-created').map { |c| deal_row(c) }
    send_csv('orm-deals', DEAL_HEADERS, rows, what: 'Deals (Zoho import)')
  end

  def tickets
    headers = ['Created Time', 'Ticket No', 'Subject', 'Status', 'Source',
               'Contact Name', 'Email', 'Mobile', 'Channel']
    rows = tagged_conversations('zoho-ticket').flat_map { |c| ticket_rows(c) }
    send_csv('orm-tickets', headers, rows, what: 'Tickets')
  end

  def emi
    headers = ['Created Time', 'Contact Name', 'Email', 'Mobile', 'City', 'Channel']
    rows = tagged_conversations('emi-enquiry').map { |c| emi_row(c) }
    send_csv('orm-emi-enquiries', headers, rows, what: 'EMI enquiries')
  end

  def overview
    data = V2::Reports::OrmOverviewBuilder.new(account: Current.account, params: report_params).build
    rows = [
      ['Conversations', data[:conversations][:total]],
      ['AI auto-replies sent', data[:ai][:auto_replies_sent]],
      ['AI auto-handled conversations', data[:ai][:auto_handled_conversations]],
      ['Awaiting a human (open)', data[:ai][:agent_needed_open]],
      ['Avg first response (seconds)', data[:first_response][:avg_seconds]],
      ['Deals created', data[:deals][:created]],
      ['Tickets raised', data[:tickets][:raised]],
      ['EMI enquiries', data[:emi][:enquiries]],
      ['Reviews received', data[:reviews][:count]],
      ['Avg review rating', data[:reviews][:avg_stars]]
    ]
    data[:conversations][:by_channel].each { |ch, n| rows << ["Conversations · #{ch}", n] }
    data[:categories].each { |cat, n| rows << ["Enquiry · #{cat}", n] }
    send_csv('orm-overview', %w[Metric Value], rows, what: 'ORM overview')
  end

  # Monthly management report for one calendar month (India time), as a PDF
  # or an Excel workbook: GET …/orm_exports/monthly?month=YYYY-MM&file_format=pdf|xlsx
  def monthly
    month = params[:month].to_s
    return render json: { error: 'month must be in YYYY-MM format' }, status: :unprocessable_entity unless month.match?(/\A\d{4}-(0[1-9]|1[0-2])\z/)

    data = V2::Reports::OrmMonthlyReportBuilder.new(account: Current.account, month: month).build
    if params[:file_format] == 'xlsx'
      send_data Reports::OrmMonthlyXlsx.new(data).render, filename: "durian-orm-report-#{month}.xlsx",
                                                          type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
      log_export('Monthly management report', "durian-orm-report-#{month}.xlsx") { [nil, { month: month }] }
    else
      send_data Reports::OrmMonthlyPdf.new(data).render, filename: "durian-orm-report-#{month}.pdf",
                                                         type: 'application/pdf'
      log_export('Monthly management report', "durian-orm-report-#{month}.pdf") { [nil, { month: month }] }
    end
  end

  # Conversation export (ISS-672): every conversation started in the range, in
  # the chosen inboxes (any channel; none chosen = all), with its full history.
  # GET …/orm_exports/conversations?since=&until=&inbox_ids=1,2&messages=false
  def conversations
    # ~10k conversations / 30k messages per 3 months build in ~20 s; longer
    # periods are downloaded in parts.
    if range.end - range.begin > 93.days
      return render json: { error: 'Pick a period of at most 3 months.' }, status: :unprocessable_entity
    end

    scope = Current.account.conversations.where(created_at: range)
    inbox_ids = params[:inbox_ids].to_s.split(',').map(&:to_i).reject(&:zero?)
    scope = scope.where(inbox_id: inbox_ids) if inbox_ids.any?
    file = Reports::ConversationExportXlsx.new(
      account: Current.account, conversations: scope.order(:created_at).preload(:contact, :inbox, :assignee, :team),
      include_messages: params[:messages] != 'false'
    ).render
    send_data file, filename: "durian-conversations-#{Date.current}.xlsx",
                    type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    log_export('Conversation export', "durian-conversations-#{Date.current}.xlsx") do
      [scope.count, period_filters.merge(inboxes: inbox_ids, messages: params[:messages] == 'false' ? 'no' : 'yes')]
    end
  end

  # Campaign chats (ISS-944): the WhatsApp chats CRM automation opened for new
  # deals, by campaign (Zoho lead source) and the date the message went out.
  # GET …/orm_exports/campaign_chats?since=&until= → counts per campaign;
  # with file_format=xlsx (and campaign=…) → the Excel.
  def campaign_chats
    return render json: { error: 'Pick a period of at most 3 months.' }, status: :unprocessable_entity if range.end - range.begin > 93.days

    chats = Reports::CampaignChats.new(account: Current.account, range: range, campaign: params[:campaign])
    return render json: { campaigns: chats.summary, totals: chats.totals } unless params[:file_format] == 'xlsx'

    send_campaign_chats(chats)
  end

  private

  def send_campaign_chats(chats)
    file_name = "durian-campaign-chats-#{Date.current}.xlsx"
    send_data Reports::CampaignChatsXlsx.new(account: Current.account, chats: chats).render,
              filename: file_name, type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    log_export('Campaign chats', file_name) { [chats.rows.size, period_filters.merge(campaign: params[:campaign].presence || 'all')] }
  end

  # Durian OS's data export log (ISS-601): who took which file, never its rows. The block gives [rows, filters];
  # nothing in it can break the download already sent.
  def log_export(what, file_name)
    DurianOs::DataExports.log do
      rows, filters = yield
      { user: Current.user, what: what, data_class: 'customers_money', file_name: file_name, rows: rows, filters: filters }
    end
  end

  def period_filters
    ist = ->(time) { time.in_time_zone('Asia/Kolkata').strftime('%Y-%m-%d %H:%M') }
    { from: ist.call(range.begin), to: ist.call(range.end) }
  end

  def range
    since = Time.zone.at((params[:since].presence || 30.days.ago.to_i).to_i)
    till  = Time.zone.at((params[:until].presence || Time.current.to_i).to_i)
    since..till
  end

  def report_params
    { since: params[:since], until: params[:until] }
  end

  # Conversations started in range that carry `label`, with contact + inbox
  # preloaded (separate queries, so the label join can't clash with eager load).
  def tagged_conversations(label)
    Current.account.conversations
           .where(created_at: range)
           .joins("INNER JOIN taggings ON taggings.taggable_id = conversations.id " \
                  "AND taggings.taggable_type = 'Conversation' AND taggings.context = 'labels'")
           .joins('INNER JOIN tags ON tags.id = taggings.tag_id')
           .where(tags: { name: label })
           .distinct
           .preload(:contact, :inbox)
  end

  def deal_row(conv)
    ca = conv.custom_attributes || {}
    owner = ca['retail_deal_owner'] || {}
    vertical = VERTICAL_LABELS.values_at(*(conv.cached_label_list_array & VERTICAL_LABELS.keys)).first
    [
      conv.created_at.strftime('%Y-%m-%d %H:%M:%S'),
      owner['owner_name'], conv.contact&.name, ca['crm_deal_id'],
      vertical || ca['phase2_category'], '',
      channel_source(conv), '', conv.inbox&.name,
      owner['city'], conv.contact&.email, mobile(conv, ca),
      owner['owner_name'], DEAL_STAGE, '', '', ''
    ]
  end

  def ticket_rows(conv)
    ca = conv.custom_attributes || {}
    tickets = ca['zoho_tickets'].presence || [ca['zoho_ticket']].compact
    tickets.map do |t|
      [t['created_at'] || conv.created_at.strftime('%Y-%m-%d %H:%M:%S'),
       t['number'] || t['id'], t['subject'], t['status'], t['source'],
       conv.contact&.name, conv.contact&.email, mobile(conv, ca), channel_source(conv)]
    end
  end

  def emi_row(conv)
    ca = conv.custom_attributes || {}
    [conv.created_at.strftime('%Y-%m-%d %H:%M:%S'), conv.contact&.name,
     conv.contact&.email, mobile(conv, ca), (ca['retail_deal_owner'] || {})['city'],
     channel_source(conv)]
  end

  def channel_source(conv)
    ct = conv.inbox&.channel_type
    CHANNEL_SOURCE[ct] || ct.to_s.split('::').last
  end

  def mobile(conv, custom_attributes)
    custom_attributes['retail_customer_phone'].presence || conv.contact&.phone_number
  end

  def send_csv(name, headers, rows, what:)
    csv = CSV.generate do |c|
      c << headers
      rows.each { |row| c << row }
    end
    send_data csv, filename: "#{name}-#{Date.current}.csv", type: 'text/csv'
    log_export(what, "#{name}-#{Date.current}.csv") { [rows.size, period_filters] }
  end

  def check_authorization
    authorize :report, :view?
  end
end
