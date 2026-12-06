/* global axios */
import ApiClient from './ApiClient';

class WhatsappConsentsAPI extends ApiClient {
  constructor() {
    super('whatsapp_consents', { accountScoped: true });
  }

  list({ page = 1, inboxId } = {}) {
    return axios.get(this.url, {
      params: { page, ...(inboxId ? { inbox_id: inboxId } : {}) },
    });
  }

  importConsents(formData) {
    return axios.post(`${this.url}/import`, formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    });
  }
}

export default new WhatsappConsentsAPI();
