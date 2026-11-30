require 'rails_helper'

# Durian OS data export log (ISS-601): what an entry holds, and the sending rules (Debtors D-250).
RSpec.describe DurianOs::DataExports do
  include ActiveJob::TestHelper

  let(:url) { 'https://durianos.test/api/os/v2/exports' }
  let(:key_env) do
    { OS_ISSUER: 'https://durianos.test', OS_REPORT_KEY: 'AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8',
      OS_REPORT_KEY_ID: 'orm-2026-11' }
  end
  let(:account) { create(:account) }
  let(:person_id) { '7b1f0c4e-2d3a-4b5c-8d9e-0f1a2b3c4d5e' }
  let(:user) { create(:user, account: account, email: 'Asha@Example.com', custom_attributes: { 'os_person_id' => person_id }) }

  def note(**args)
    defaults = { user: user, what: 'Deals (Zoho import)', data_class: 'customers_money', file_name: 'orm-deals-2026-11-30.csv',
                 rows: 12, filters: { from: '2026-11-01', to: '2026-11-30' } }
    described_class.note(**defaults, **args)
  end

  describe '.note' do
    it 'keeps one entry in Durian OS words and queues the sender' do
      id = nil
      expect { id = note }.to have_enqueued_job(DurianOs::DataExportsJob)
      row = DurianOs::DataExport.find(id)
      expect(row.status).to eq('waiting')
      expect(row.entry).to include('id' => id, 'tag' => 'data_export', 'dataClass' => 'customers_money', 'source' => 'screen',
                                   'personId' => person_id, 'personEmail' => 'asha@example.com',
                                   'what' => 'Deals (Zoho import)', 'format' => 'csv', 'rowCount' => 12,
                                   'filters' => 'orm-deals-2026-11-30.csv; from=2026-11-01; to=2026-11-30')
      expect(Time.iso8601(row.entry['at'])).to be_within(5.seconds).of(Time.current)
    end

    it 'names the admin in a View as, and the person looked at in the filters' do
      admin = create(:user, email: 'admin@example.com', custom_attributes: { 'os_person_id' => '0f1a2b3c-4d5e-4f60-8a1b-2c3d4e5f6a7b' })
      view_as = DurianOs::ViewAs::Session.new(by_email: admin.email, by_name: 'Admin', imp: 'v1', imp_exp: 1.hour.from_now.to_i)
      DurianOs::Current.set(view_as: view_as, user: user) do
        row = DurianOs::DataExport.find(note)
        expect(row.entry).to include('personEmail' => 'admin@example.com', 'personId' => '0f1a2b3c-4d5e-4f60-8a1b-2c3d4e5f6a7b')
        expect(row.entry['filters']).to include('viewing as asha@example.com')
      end
    end

    it 'keeps an entry naming nobody as refused, never sent' do
      nobody = build(:user, email: 'no-at-sign')
      id = described_class.note(user: nobody, what: 'X', data_class: 'people')
      expect(DurianOs::DataExport.find(id)).to have_attributes(status: 'refused', last_error: 'no_person')
    end

    it 'caps text the way Durian OS counts it and never raises' do
      row = DurianOs::DataExport.find(note(what: 'w' * 300, filters: { q: 'x' * 600 }))
      expect(row.entry['what'].length).to eq(200)
      expect(row.entry['filters'].length).to eq(500)
      expect(described_class.note(user: user, what: 'X', data_class: 'secret')).to be_nil
      expect(described_class.log { raise 'boom' }).to be_nil
    end
  end

  describe '.send_due' do
    let!(:first) { DurianOs::DataExport.find(note) }
    let!(:second) { DurianOs::DataExport.find(note(what: 'Tickets')) }

    it 'does nothing while the key is not set' do
      expect(described_class.send_due(post: ->(_) { raise 'must not post' })).to eq(sent: 0, refused: 0, waiting: 0)
    end

    it 'posts a signed batch and marks it sent' do
      stub = stub_request(:post, url).to_return(status: 202, body: '{"accepted":2,"duplicates":0}')
      with_modified_env(key_env) { expect(described_class.send_due).to eq(sent: 2, refused: 0, waiting: 0) }
      expect(stub.with { |req| JSON.parse(req.body)['app'] == 'orm' && req.headers['X-Os-Key-Id'] == 'orm-2026-11' &&
                               req.headers['X-Os-Signature'].start_with?('v1=') }).to have_been_made
      expect([first.reload.status, second.reload.status]).to eq(%w[sent sent])
    end

    it 'refuses the entry Durian OS names for good and sends the rest' do
      answers = [[400, { 'error' => { 'code' => 'unknown_data_class', 'index' => 1, 'field' => 'dataClass' } }], [202, {}]]
      posted = []
      with_modified_env(key_env) do
        out = described_class.send_due(post: lambda { |body|
          posted << JSON.parse(body)['entries'].pluck('id')
          answers.shift
        })
        expect(out).to eq(sent: 1, refused: 1, waiting: 0)
      end
      expect(posted.first).to contain_exactly(first.id, second.id)
      kept, refused = posted.first
      expect(posted.second).to eq([kept])
      expect(DurianOs::DataExport.find(refused)).to have_attributes(status: 'refused', last_error: 'unknown_data_class:dataClass')
      expect(DurianOs::DataExport.find(kept).status).to eq('sent')
    end

    it 'keeps everything waiting, to go again later, when Durian OS is unreachable or refuses the post itself' do
      [['Errno::ECONNREFUSED', nil], [401, nil], [400, { 'error' => { 'code' => 'no_entries' } }]].each do |answer|
        DurianOs::DataExport.update_all(next_at: 1.minute.ago)
        with_modified_env(key_env) { described_class.send_due(post: ->(_) { answer }) }
      end
      expect(first.reload).to have_attributes(status: 'waiting', attempts: 3, last_error: 'HTTP 400 no_entries')
      expect(first.next_at).to be_within(30.seconds).of(15.minutes.from_now)
    end
  end

end

RSpec.describe 'Durian OS data export log on the export routes', type: :request do
  include ActiveJob::TestHelper

  let(:account) { create(:account) }
  let(:admin) { create(:user, account: account, role: :administrator) }

  describe 'the export routes' do
    it 'logs a CSV taken from Reports' do
      expect do
        get "/api/v1/accounts/#{account.id}/orm_exports/deals", headers: admin.create_new_auth_token
      end.to change(DurianOs::DataExport, :count).by(1)
      expect(response).to have_http_status(:success)
      expect(DurianOs::DataExport.last.entry).to include('what' => 'Deals (Zoho import)', 'format' => 'csv', 'rowCount' => 0)
    end

    it 'takes only the fixed kinds a browser may report' do
      post "/api/v1/accounts/#{account.id}/durian_os_exports", headers: admin.create_new_auth_token,
                                                                params: { kind: 'conversation_heatmap', rows: 24, file_name: 'h.csv' }
      expect(response).to have_http_status(:no_content)
      expect(DurianOs::DataExport.last.entry).to include('source' => 'browser', 'what' => 'Conversation traffic heatmap', 'rowCount' => 24)
      post "/api/v1/accounts/#{account.id}/durian_os_exports", headers: admin.create_new_auth_token, params: { kind: 'anything' }
      expect(response).to have_http_status(:unprocessable_entity)
    end

    it 'logs who asked for the contacts file, with the rows the job wrote' do
      perform_enqueued_jobs(only: Account::ContactsExportJob) do
        post "/api/v1/accounts/#{account.id}/contacts/export", headers: admin.create_new_auth_token, as: :json
      end
      expect(response).to have_http_status(:success)
      expect(DurianOs::DataExport.last.entry).to include('what' => 'Contacts', 'personEmail' => admin.email, 'format' => 'csv')
    end
  end
end
