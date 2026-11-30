# Durian OS data export log (Work OS ISS-601): every file with business data that leaves ORM is kept here first and
# then told to Durian OS (DurianOs::DataExports). Additive: one new table, nothing else changes.
# `entry` is exactly what is posted to POST /api/os/v2/exports (its id is the entry's own, so a resend is not stored
# twice there). waiting: not taken yet, sent again from next_at; sent: Durian OS took it; refused: Durian OS refused
# it (400, last_error says why) or it names nobody. A refused row is kept, never sent again and never deleted.
class CreateDurianOsDataExports < ActiveRecord::Migration[7.1]
  def change
    create_table :durian_os_data_exports, id: :uuid, default: nil do |t|
      t.datetime :at, null: false
      t.jsonb :entry, null: false
      t.string :status, null: false, default: 'waiting'
      t.integer :attempts, null: false, default: 0
      t.datetime :next_at, null: false, default: -> { 'CURRENT_TIMESTAMP' }
      t.datetime :sent_at
      t.string :last_error, null: false, default: ''
      t.datetime :created_at, null: false, default: -> { 'CURRENT_TIMESTAMP' }
    end
    add_index :durian_os_data_exports, :next_at, where: "status = 'waiting'", name: 'index_durian_os_data_exports_waiting'
  end
end
