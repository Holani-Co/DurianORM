# Durian OS data export log (Work OS ISS-601): a file the dashboard builds in the browser, told to Durian OS by ORM's
# server (source browser; DurianOs::DataExports). Today that is the Reports heatmap CSV for one inbox or a month,
# which the browser makes from the heatmap it shows. Only the fixed kinds below are taken; the browser sends the
# kind, the file's name, the row count and what was picked, never the rows. Same access as the reports themselves.
#
#   POST /api/v1/accounts/:account_id/durian_os_exports  { kind, file_name, rows, inbox, period }  -> 204
class Api::V1::Accounts::DurianOsExportsController < Api::V1::Accounts::BaseController
  KINDS = {
    'conversation_heatmap' => { what: 'Conversation traffic heatmap', data_class: 'customers_money' },
    'resolution_heatmap' => { what: 'Resolution heatmap', data_class: 'customers_money' }
  }.freeze

  before_action :check_authorization

  def create
    kind = KINDS[params[:kind].to_s]
    return head :unprocessable_entity if kind.nil?

    rows = Integer(params[:rows].to_s, exception: false)
    DurianOs::DataExports.log do
      { user: Current.user, what: kind[:what], data_class: kind[:data_class], source: 'browser',
        file_name: params[:file_name].to_s.first(200).presence, rows: rows,
        filters: { inbox: params[:inbox].to_s.first(100), period: params[:period].to_s.first(100) } }
    end
    head :no_content
  end

  private

  def check_authorization
    authorize :report, :view?
  end
end
