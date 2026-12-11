json.meta do
  json.count @consents_count
  json.current_page @current_page
  json.per_page Api::V1::Accounts::WhatsappConsentsController::PER_PAGE
end
json.payload do
  json.array! @whatsapp_consents, partial: 'api/v1/models/whatsapp_consent', as: :whatsapp_consent
end
