/* global axios */

import ApiClient from './ApiClient';

// Durian OS data export log (ISS-601): a file the dashboard built in the
// browser, reported by ORM's server. The kind, name, row count and what was
// picked; never the rows.
class DurianOsExportsAPI extends ApiClient {
  constructor() {
    super('durian_os_exports', { accountScoped: true });
  }

  report(payload) {
    return axios.post(this.url, payload);
  }
}

export default new DurianOsExportsAPI();
