<script setup>
// Settings → WhatsApp Billing. Per WhatsApp number: sending or blocked (with
// the reason and Meta's Pay Now link), Meta's spend, and failed messages per
// day by reason. Meta does not let us read the remaining balance.
import { ref, onMounted } from 'vue';
import { useI18n } from 'vue-i18n';
import { useMapGetter } from 'dashboard/composables/store';

const { t } = useI18n();
const accountId = useMapGetter('getCurrentAccountId');
const axios = window.axios;

const loading = ref(true);
const error = ref(false);
const data = ref({ numbers: [], alert_to: [], alert_cc: [] });

const load = async () => {
  loading.value = true;
  error.value = false;
  try {
    const response = await axios.get(
      `/api/v1/accounts/${accountId.value}/whatsapp_billing`
    );
    data.value = response.data;
  } catch {
    error.value = true;
  } finally {
    loading.value = false;
  }
};

onMounted(load);

const when = value =>
  value
    ? new Date(value).toLocaleString('en-IN', {
        day: '2-digit',
        month: 'short',
        hour: '2-digit',
        minute: '2-digit',
      })
    : '-';

const money = value =>
  `₹${Number(value || 0).toLocaleString('en-IN', { maximumFractionDigits: 2 })}`;

const categories = spend =>
  Object.entries(spend?.this_month?.by_category || {}).sort(
    (a, b) => b[1] - a[1]
  );
</script>

<template>
  <div class="w-full max-w-4xl">
    <div class="flex items-start justify-between gap-4 mb-6">
      <div>
        <h1 class="text-xl font-semibold text-n-slate-12">
          {{ t('WHATSAPP_BILLING.HEADER') }}
        </h1>
        <p class="mt-1 text-sm text-n-slate-11">
          {{ t('WHATSAPP_BILLING.DESCRIPTION') }}
        </p>
      </div>
      <button
        type="button"
        class="flex items-center gap-1.5 px-3 py-1.5 text-sm rounded-lg border border-n-weak text-n-slate-12 hover:bg-n-alpha-2"
        :disabled="loading"
        @click="load"
      >
        <span class="i-lucide-refresh-cw size-4" />
        {{ t('WHATSAPP_BILLING.REFRESH') }}
      </button>
    </div>

    <div v-if="loading" class="py-10 text-sm text-n-slate-11">
      {{ t('WHATSAPP_BILLING.LOADING') }}
    </div>
    <div
      v-else-if="error"
      class="p-4 text-sm border rounded-lg border-n-weak bg-n-alpha-2 text-n-ruby-11"
    >
      {{ t('WHATSAPP_BILLING.ERROR') }}
    </div>

    <div v-else class="flex flex-col gap-6">
      <div
        v-for="n in data.numbers"
        :key="n.inbox_id"
        class="p-4 border rounded-xl border-n-weak"
      >
        <div class="flex flex-wrap items-center justify-between gap-2 mb-3">
          <div>
            <div class="text-base font-semibold text-n-slate-12">
              {{ n.inbox_name }}
            </div>
            <div class="text-sm text-n-slate-11">{{ n.phone }}</div>
          </div>
          <span
            class="px-2.5 py-1 text-xs font-semibold rounded-full"
            :class="
              n.blocked
                ? 'bg-n-ruby-3 text-n-ruby-11'
                : 'bg-n-teal-3 text-n-teal-11'
            "
          >
            {{
              n.blocked
                ? t('WHATSAPP_BILLING.BLOCKED')
                : t('WHATSAPP_BILLING.SENDING')
            }}
          </span>
        </div>

        <div
          v-if="n.blocked"
          class="p-3 mb-4 text-sm rounded-lg bg-n-ruby-2 text-n-slate-12"
        >
          <div class="font-semibold text-n-ruby-11">
            {{ n.reason }} ({{ t('WHATSAPP_BILLING.META_ERROR') }} {{ n.code }})
          </div>
          <p class="mt-1">{{ n.meaning }}</p>
          <p class="mt-1">
            {{ t('WHATSAPP_BILLING.SINCE') }} <b>{{ when(n.since) }}</b>
          </p>
          <p class="mt-1">{{ n.fix }}</p>
          <a
            v-if="n.code === '131042'"
            :href="n.pay_link"
            target="_blank"
            rel="noopener noreferrer"
            class="inline-flex items-center gap-1.5 px-3 py-1.5 mt-3 text-sm font-medium text-white rounded-lg bg-n-ruby-9 hover:opacity-90"
          >
            <span class="i-lucide-credit-card size-4" />
            {{ t('WHATSAPP_BILLING.PAY_NOW') }}
          </a>
        </div>
        <p v-else class="mb-4 text-sm text-n-slate-11">
          {{ t('WHATSAPP_BILLING.LAST_DELIVERED') }}
          {{ when(n.last_delivered_at) }}
        </p>

        <div class="mb-1 text-sm font-medium text-n-slate-12">
          {{ t('WHATSAPP_BILLING.SPEND') }}
        </div>
        <div v-if="n.spend" class="grid grid-cols-3 gap-3 mb-2">
          <div
            v-for="period in ['today', 'last_7_days', 'this_month']"
            :key="period"
            class="p-3 rounded-lg bg-n-alpha-2"
          >
            <div class="text-xs text-n-slate-11">
              {{ t(`WHATSAPP_BILLING.PERIOD.${period.toUpperCase()}`) }}
            </div>
            <div class="text-lg font-semibold text-n-slate-12">
              {{ money(n.spend[period].total) }}
            </div>
            <div class="text-xs text-n-slate-11">
              {{ n.spend[period].messages }}
              {{ t('WHATSAPP_BILLING.PAID_MESSAGES') }}
            </div>
          </div>
        </div>
        <p v-if="n.spend" class="mb-4 text-xs text-n-slate-11">
          <span
            v-for="[cat, cost] in categories(n.spend)"
            :key="cat"
            class="mr-3"
          >
            {{ cat }}: {{ money(cost) }}
          </span>
          <br />
          {{ t('WHATSAPP_BILLING.NO_BALANCE') }}
        </p>
        <p v-else class="mb-4 text-sm text-n-slate-11">
          {{ t('WHATSAPP_BILLING.SPEND_UNAVAILABLE') }}
        </p>

        <div class="mb-1 text-sm font-medium text-n-slate-12">
          {{ t('WHATSAPP_BILLING.FAILURES') }}
        </div>
        <p v-if="!n.failures_by_day.length" class="text-sm text-n-slate-11">
          {{ t('WHATSAPP_BILLING.NO_FAILURES') }}
        </p>
        <table v-else class="w-full text-sm">
          <thead>
            <tr class="text-left text-n-slate-11">
              <th class="py-1 font-normal">{{ t('WHATSAPP_BILLING.DAY') }}</th>
              <th class="py-1 font-normal">
                {{ t('WHATSAPP_BILLING.REASON') }}
              </th>
              <th class="py-1 font-normal text-right">
                {{ t('WHATSAPP_BILLING.COUNT') }}
              </th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="row in n.failures_by_day"
              :key="`${row.date}-${row.reason}`"
              class="border-t border-n-weak"
            >
              <td class="py-1 text-n-slate-12">{{ row.date }}</td>
              <td
                class="py-1"
                :class="
                  row.blocking
                    ? 'text-n-ruby-11 font-medium'
                    : 'text-n-slate-12'
                "
              >
                {{ row.reason }}
              </td>
              <td class="py-1 text-right text-n-slate-12">{{ row.count }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <div class="p-4 text-sm border rounded-xl border-n-weak text-n-slate-11">
        <div class="mb-1 font-medium text-n-slate-12">
          {{ t('WHATSAPP_BILLING.ALERTS') }}
        </div>
        <p>{{ t('WHATSAPP_BILLING.ALERTS_HINT') }}</p>
        <p class="mt-1">
          {{ t('WHATSAPP_BILLING.ALERT_TO') }}
          {{ data.alert_to.join(', ') || t('WHATSAPP_BILLING.NOBODY') }}
        </p>
        <p v-if="data.alert_cc.length">
          {{ t('WHATSAPP_BILLING.ALERT_CC') }} {{ data.alert_cc.join(', ') }}
        </p>
      </div>
    </div>
  </div>
</template>
