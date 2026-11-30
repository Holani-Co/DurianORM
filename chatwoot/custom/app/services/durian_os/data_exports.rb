# Every file with business data that leaves ORM, told to Durian OS's export log (Work OS ISS-601): one entry per
# export, tagged data_export, posted to POST <OS_ISSUER>/api/os/v2/exports and signed with ORM's own report key like
# a change report (contract 3.6). Durian OS's fixed words (data classes, sources, limits) are its
# src/lib/data-export-rules.ts; the same rules as Debtors' data_exports.py (D-250).
#
#   note(...)   where a file leaves ORM: keeps the entry in durian_os_data_exports and queues the sender. It never
#               raises and never waits on Durian OS, so a download is never blocked or slowed by it.
#   send_due    posts what is waiting and due, oldest first, at most 200 a post, signed afresh each time. Run by
#               DurianOs::DataExportsJob: queued by note, and every 5 minutes from config/schedule.yml.
#
# An entry says who took the file (their Durian OS person id when known, and their email), what (the report's name),
# the format, the row count, a short summary of the filters and when. Never the data. In a View as it names the
# admin looking, with "viewing as <person>" in the filters. Durian OS refusing an entry (a 400 about the entry) marks
# it refused for good, with the reason kept on the row and a log line; anything else (Durian OS unreachable, 401,
# 5xx, a 400 about the post itself) keeps it waiting: again after 1, 5 and 15 minutes, then hourly, until Durian OS
# takes it. Off (OS_REPORT_KEY or OS_REPORT_KEY_ID unset): entries are kept and nothing is posted.
module DurianOs::DataExports
  TAG = 'data_export'.freeze
  DATA_CLASSES = %w[customers_money stock people tenders_bids production documents].freeze
  SOURCES = %w[screen ai browser].freeze
  LIMITS = { what: 200, format: 20, filters: 500, person_email: 320 }.freeze # Durian OS refuses longer
  MAX_ENTRIES = 200
  TIMEOUT = 5
  RETRY_SECONDS = [60, 300, 900, 3600].freeze
  # A 400 that names no entry and is about the post (an ORM bug: the app, the body, the batch's size): the entries
  # wait, never refused for good.
  POST_ERRORS = %w[bad_json bad_body wrong_app no_entries too_many_entries].freeze
  # One sender at a time across Puma and Sidekiq (a Postgres advisory lock; the number is ISS-601's).
  LOCK_KEY = 601_601
  UUID = /\A\h{8}-\h{4}-\h{4}-\h{4}-\h{12}\z/

  module_function

  def on?
    DurianOs::Config.report_key_id.present? && DurianOs::Config.report_key.present?
  rescue DurianOs::Config::InvalidReportKey
    false
  end

  def url
    ENV.fetch('OS_EXPORTS_URL', '').strip.presence || "#{DurianOs::Config.os_issuer.chomp('/')}/api/os/v2/exports"
  end

  # Where a file has just been sent: the block gives note's arguments, so nothing it reads (a count, a parameter) can
  # break the response already rendered. DurianOs::DataExports.log { { user:, what:, data_class:, ... } }
  def log
    note(**yield)
  rescue StandardError => e
    Rails.logger.error("[DurianOS] export not logged: #{e.class}: #{e.message.to_s.first(200)}")
    nil
  end

  # Keeps one export's entry and queues the sender. Returns the entry's id, or nil when it could not be kept (logged).
  # `actor` is actor_for's hash when the file is made later (a job); otherwise it is read from the request now.
  def note(what:, data_class:, user: nil, file_name: nil, format: nil, rows: nil, filters: {}, source: nil, actor: nil)
    actor = (actor || actor_for(user)).to_h.stringify_keys
    entry = build_entry(actor, what: what, data_class: data_class, file_name: file_name, format: format, rows: rows,
                               filters: filters, source: source)
    nobody = entry[:personId].nil? && entry[:personEmail].nil?
    DurianOs::DataExport.create!(id: entry[:id], at: Time.iso8601(entry[:at]), entry: entry,
                                 status: nobody ? 'refused' : 'waiting', last_error: nobody ? 'no_person' : '')
    wake unless nobody
    entry[:id]
  rescue StandardError => e
    Rails.logger.error("[DurianOS] export not logged (#{what}): #{e.class}: #{e.message.to_s.first(200)}")
    nil
  end

  # Who is taking the file: in a View as, the Durian OS admin looking (and the person looked at); else the person.
  def actor_for(user = nil)
    user ||= Current.user
    view_as = DurianOs::Current.view_as
    if view_as.respond_to?(:by_email) && view_as.by_email.present?
      email = view_as.by_email.to_s.strip.downcase
      admin = User.find_by(email: email)
      return { 'email' => email, 'person_id' => admin&.os_person_id, 'viewing_as' => user&.email.to_s, 'ai' => false }
    end
    { 'email' => user&.email.to_s.strip.downcase.presence,
      'person_id' => user.respond_to?(:os_person_id) ? user.os_person_id : nil,
      'viewing_as' => nil, 'ai' => DurianOs::Current.ai.present? }
  end

  # One entry in Durian OS's shape (data-export-rules.ts parseExportBatch).
  def build_entry(actor, what:, data_class:, file_name: nil, format: nil, rows: nil, filters: {}, source: nil)
    raise ArgumentError, "unknown data class #{data_class}" unless DATA_CLASSES.include?(data_class)

    fmt = (format.presence || File.extname(file_name.to_s).delete('.')).to_s.downcase
    email = actor['email'].to_s.strip.downcase
    person_id = actor['person_id'].to_s.strip.downcase
    { id: SecureRandom.uuid, tag: TAG, dataClass: data_class,
      source: SOURCES.include?(source) ? source : (actor['ai'] ? 'ai' : 'screen'),
      personId: person_id.match?(UUID) ? person_id : nil,
      personEmail: email.include?('@') ? cap(email, LIMITS[:person_email]) : nil,
      what: cap(what.presence || 'Export', LIMITS[:what]),
      format: fmt.present? ? cap(fmt, LIMITS[:format]) : nil,
      rowCount: rows.is_a?(Integer) && rows >= 0 ? rows : nil,
      filters: filters_text(file_name, filters, actor['viewing_as']).presence,
      at: Time.now.utc.iso8601(3) }
  end

  # The filters in a few words: the file's name, "viewing as", then every filter given (empty ones left out).
  def filters_text(file_name, filters, viewing_as = nil)
    parts = []
    parts << file_name.to_s if file_name.present?
    parts << "viewing as #{viewing_as}" if viewing_as.present?
    (filters || {}).each do |key, value|
      text = flat(value)
      parts << "#{key}=#{text}" if text.present?
    end
    cap(parts.join('; '), LIMITS[:filters])
  end

  def flat(value)
    case value
    when Array then value.map { |v| flat(v) }.compact_blank.join(',')
    when Hash then value.filter_map { |k, v| (t = flat(v)).present? ? "#{k}:#{t}" : nil }.join(',')
    else value.to_s
    end
  end

  # Durian OS counts a JavaScript string's length: a character beyond U+FFFF counts twice.
  def cap(text, limit)
    text = text.to_s.split.join(' ')
    return text if js_length(text) <= limit

    text = text[0...-1] while js_length(text) > limit - 1
    "#{text}…"
  end

  def js_length(text)
    text.encode('UTF-16LE').bytesize / 2
  end

  def wake
    DurianOs::DataExportsJob.perform_later
  rescue StandardError => e
    # Redis down: the entry waits for the 5-minute run.
    Rails.logger.error("[DurianOS] export sender not queued: #{e.class}")
  end

  # ---- sending ------------------------------------------------------------------------------------------------
  # Posts the entries that are waiting and due: {sent:, refused:, waiting:}. `post` stands in for the HTTP call in
  # specs: ->(body) { [status, parsed_json_or_nil] }.
  def send_due(post: nil)
    out = { sent: 0, refused: 0, waiting: 0 }
    return out unless on?

    with_lock do
      50.times do # a backlog goes in posts of 200; a refused entry's batch goes again at once
        rows = DurianOs::DataExport.where(status: 'waiting').where('next_at <= ?', Time.current)
                                   .order(:at, :id).limit(MAX_ENTRIES).to_a
        break if rows.empty?

        break unless post_batch(rows, post, out)
      end
    end
    out
  end

  # One post. True to go on with the next batch, false to stop for now.
  def post_batch(rows, post, out)
    ids = rows.map(&:id)
    body = { app: DurianOs::Config::APP_KEY, entries: rows.map(&:entry) }.to_json
    status, answer = post ? post.call(body) : deliver(body)
    if [200, 202].include?(status)
      DurianOs::DataExport.where(id: ids)
                          .update_all(['status = ?, sent_at = ?, attempts = attempts + 1, last_error = ?', 'sent', Time.current, ''])
      out[:sent] += ids.size
      return true
    end
    return refused_or_later(rows, answer, out) if status == 400

    later(ids, status.is_a?(Integer) ? "HTTP #{status}" : status.to_s)
    out[:waiting] += ids.size
    false
  end

  def refused_or_later(rows, answer, out)
    error = answer.is_a?(Hash) && answer['error'].is_a?(Hash) ? answer['error'] : {}
    code = error['code'].to_s.presence || 'bad_request'
    index = error['index']
    if index.is_a?(Integer) && index >= 0 && index < rows.size
      # Durian OS stored nothing: the one it named is refused, the rest go again in the next post
      refuse([rows[index]], "#{code}:#{error['field']}")
      out[:refused] += 1
      return true
    end
    unless POST_ERRORS.include?(code)
      refuse(rows, code)
      out[:refused] += rows.size
      return true
    end
    later(rows.map(&:id), "HTTP 400 #{code}")
    out[:waiting] += rows.size
    false
  end

  def refuse(rows, error)
    DurianOs::DataExport.where(id: rows.map(&:id))
                        .update_all(['status = ?, attempts = attempts + 1, last_error = ?', 'refused', error.first(200)])
    rows.each do |row|
      Rails.logger.warn("[DurianOS] export entry #{row.id} refused by Durian OS (#{error}): #{row.entry['what']}")
    end
  end

  def later(ids, error)
    waits = "ARRAY[#{RETRY_SECONDS.join(',')}]"
    DurianOs::DataExport.where(id: ids).update_all(
      ["attempts = attempts + 1, last_error = ?, next_at = now() + make_interval(secs => (#{waits})[least(attempts + 1, " \
       "#{RETRY_SECONDS.size})])", error.to_s.first(200)]
    )
  end

  def deliver(body)
    uri = URI.parse(url)
    timestamp = Time.now.to_i
    request = Net::HTTP::Post.new(uri.request_uri, DurianOs::Reporter.headers(body, timestamp))
    request.body = body
    http = Net::HTTP.new(uri.host, uri.port)
    http.use_ssl = uri.scheme == 'https'
    http.open_timeout = TIMEOUT
    http.read_timeout = TIMEOUT
    http.write_timeout = TIMEOUT
    response = http.request(request)
    [response.code.to_i, parse(response.body)]
  rescue StandardError => e # unreachable, timed out, TLS: the batch waits and goes again later
    [e.class.name, nil]
  end

  def parse(text)
    JSON.parse(text.to_s)
  rescue JSON::ParserError
    nil
  end

  def with_lock
    connection = ActiveRecord::Base.connection
    return unless connection.select_value("SELECT pg_try_advisory_lock(#{LOCK_KEY})")

    begin
      yield
    ensure
      connection.select_value("SELECT pg_advisory_unlock(#{LOCK_KEY})")
    end
  end

  def status
    counts = DurianOs::DataExport.group(:status).count
    { waiting: counts['waiting'].to_i, sent: counts['sent'].to_i, refused: counts['refused'].to_i,
      next_at: DurianOs::DataExport.where(status: 'waiting').minimum(:next_at),
      last_sent: DurianOs::DataExport.maximum(:sent_at) }
  end
end
