import { frontendURL } from 'dashboard/helper/URLHelper';
import SettingsWrapper from '../SettingsWrapper.vue';

const Index = () => import('./Index.vue');

// Admin-only "WhatsApp Billing" settings section: is each WhatsApp number
// sending, the Pay Now link when Meta blocks it, spend and failures by reason.
export default {
  routes: [
    {
      path: frontendURL('accounts/:accountId/settings/whatsapp-billing'),
      component: SettingsWrapper,
      children: [
        {
          path: '',
          name: 'whatsapp_billing_index',
          component: Index,
          meta: {
            permissions: ['administrator'],
          },
        },
      ],
    },
  ],
};
