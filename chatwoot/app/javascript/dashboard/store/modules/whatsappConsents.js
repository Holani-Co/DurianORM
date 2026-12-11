import * as MutationHelpers from 'shared/helpers/vuex/mutationHelpers';
import types from '../mutation-types';
import WhatsappConsentsAPI from '../../api/whatsappConsents';

export const state = {
  records: [],
  // The account holds 70k+ consents — the list is fetched one page at a time.
  meta: { count: 0, currentPage: 1, perPage: 25, inboxId: '' },
  uiFlags: { isFetching: false, isCreating: false, isImporting: false },
};

export const getters = {
  getConsents: currentState => currentState.records,
  getUIFlags: currentState => currentState.uiFlags,
  getMeta: currentState => currentState.meta,
};

export const actions = {
  get: async ({ commit, state: currentState }, { page = 1, inboxId } = {}) => {
    const inbox = inboxId ?? currentState.meta.inboxId;
    commit(types.SET_WHATSAPP_CONSENT_UI_FLAG, { isFetching: true });
    try {
      const { data } = await WhatsappConsentsAPI.list({ page, inboxId: inbox });
      commit(types.SET_WHATSAPP_CONSENTS, data.payload);
      commit(types.SET_WHATSAPP_CONSENTS_META, {
        count: data.meta.count,
        currentPage: data.meta.current_page,
        perPage: data.meta.per_page,
        inboxId: inbox,
      });
    } finally {
      commit(types.SET_WHATSAPP_CONSENT_UI_FLAG, { isFetching: false });
    }
  },
  create: async ({ commit }, consent) => {
    commit(types.SET_WHATSAPP_CONSENT_UI_FLAG, { isCreating: true });
    try {
      const response = await WhatsappConsentsAPI.create({
        whatsapp_consent: consent,
      });
      commit(types.ADD_WHATSAPP_CONSENT, response.data);
      return response.data;
    } finally {
      commit(types.SET_WHATSAPP_CONSENT_UI_FLAG, { isCreating: false });
    }
  },
  import: async ({ commit }, { file, inboxId, label }) => {
    commit(types.SET_WHATSAPP_CONSENT_UI_FLAG, { isImporting: true });
    try {
      const formData = new FormData();
      formData.append('import_file', file);
      formData.append('inbox_id', inboxId);
      formData.append('label', label);
      await WhatsappConsentsAPI.importConsents(formData);
    } finally {
      commit(types.SET_WHATSAPP_CONSENT_UI_FLAG, { isImporting: false });
    }
  },
};

export const mutations = {
  [types.SET_WHATSAPP_CONSENT_UI_FLAG](currentState, data) {
    currentState.uiFlags = { ...currentState.uiFlags, ...data };
  },
  [types.SET_WHATSAPP_CONSENTS]: MutationHelpers.set,
  [types.SET_WHATSAPP_CONSENTS_META](currentState, meta) {
    currentState.meta = { ...currentState.meta, ...meta };
  },
  [types.ADD_WHATSAPP_CONSENT]: MutationHelpers.create,
};

export default { namespaced: true, actions, state, getters, mutations };
