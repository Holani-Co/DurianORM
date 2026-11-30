# One file with business data that left ORM, kept until Durian OS's export log takes it (ISS-601,
# DurianOs::DataExports). Rows are only added and their sending state updated; never deleted.
class DurianOs::DataExport < ApplicationRecord
  self.table_name = 'durian_os_data_exports'

  STATUSES = %w[waiting sent refused].freeze

  validates :status, inclusion: { in: STATUSES }
end
