# Durian — Campaign Chats as Excel: a Summary sheet (counts per campaign) and a
# Chats sheet (one row per chat with its ID, link, deal, how it ended and the
# conversation itself, so a showroom reading it knows what the customer said).
class Reports::CampaignChatsXlsx
  TZ = 'Asia/Kolkata'.freeze
  SUMMARY_HEADERS = ['Campaign', 'Chats', 'Customer replied', 'Resolved automatically', 'Resolved by the team / AI', 'Open'].freeze
  HEADERS = ['Conversation ID', 'Link', 'Campaign', 'Deal No', 'Inbox', 'Deal message sent', 'Customer replied',
             'Last customer message', 'Status', 'Resolved on', 'Customer name', 'Phone', 'Assigned agent',
             'Conversation'].freeze
  TYPES = [:string] * HEADERS.size
  WIDTHS = [14, 46, 24, 14, 20, 18, 12, 18, 24, 18, 26, 18, 18, 80].freeze
  TRANSCRIPT_MAX = 4000 # characters per cell, newest messages kept
  OUTCOMES = { 'auto_resolved' => 'Resolved automatically', 'resolved' => 'Resolved', 'open' => 'Open' }.freeze

  def initialize(account:, chats:)
    @account = account
    @chats = chats
  end

  def render
    package = Axlsx::Package.new
    workbook = package.workbook
    @header = workbook.styles.add_style(b: true, fg_color: 'FFFFFF', bg_color: '1F3864', alignment: { wrap_text: true, vertical: :center })
    @bold = workbook.styles.add_style(b: true)
    workbook.add_worksheet(name: 'Summary') { |sheet| fill_summary(sheet) }
    workbook.add_worksheet(name: 'Chats') { |sheet| fill_chats(sheet) }
    package.to_stream.read
  end

  private

  def fill_summary(sheet)
    sheet.add_row SUMMARY_HEADERS, style: @header
    @chats.summary.each { |line| sheet.add_row summary_row(line[:campaign], line) }
    sheet.add_row summary_row('Total', @chats.totals), style: @bold
    sheet.column_widths 28, 10, 18, 22, 24, 10
  end

  def summary_row(name, counts)
    [name, counts[:chats], counts[:replied], counts[:auto_resolved], counts[:resolved], counts[:open]]
  end

  def fill_chats(sheet)
    sheet.add_row HEADERS, style: @header
    @chats.rows.each { |row| sheet.add_row chat_row(row), types: TYPES }
    sheet.column_widths(*WIDTHS)
    sheet.auto_filter = "A1:#{('A'..'Z').to_a[HEADERS.size - 1]}#{@chats.rows.size + 1}"
    sheet.sheet_view.pane do |pane|
      pane.top_left_cell = 'A2'
      pane.state = :frozen_split
      pane.y_split = 1
    end
  end

  def chat_row(row)
    conv = row.conversation
    [conv.display_id.to_s, link(conv), row.campaign, row.deal_no, conv.inbox&.name, time(row.deal_at),
     row.replied? ? 'Yes' : 'No', time(row.last_customer_at), OUTCOMES[row.outcome], time(row.resolved_at),
     *people(conv), transcripts[conv.id]]
  end

  def people(conv)
    [conv.contact&.name, conv.contact&.phone_number, conv.assignee&.name]
  end

  # conversation id → "17 Dec 11:47 Durian: …\n17 Dec 12:02 Customer: …" (no internal notes).
  def transcripts
    @transcripts ||= Message.where(conversation_id: @chats.rows.map { |row| row.conversation.id },
                                   private: false, message_type: %i[incoming outgoing])
                            .where.not(content: [nil, '']).reorder(:created_at)
                            .pluck(:conversation_id, :message_type, :created_at, :content)
                            .group_by(&:first)
                            .transform_values { |messages| transcript(messages) }
  end

  def transcript(messages)
    text = messages.map do |_id, type, at, content|
      "#{time(at)} #{type == 'incoming' ? 'Customer' : 'Durian'}: #{content.squish}"
    end.join("\n")
    text.length > TRANSCRIPT_MAX ? "…#{text.last(TRANSCRIPT_MAX - 1)}" : text
  end

  def link(conv)
    "#{ENV.fetch('FRONTEND_URL', '')}/app/accounts/#{@account.id}/conversations/#{conv.display_id}"
  end

  def time(value)
    value&.in_time_zone(TZ)&.strftime('%d %b %Y %H:%M')
  end
end
