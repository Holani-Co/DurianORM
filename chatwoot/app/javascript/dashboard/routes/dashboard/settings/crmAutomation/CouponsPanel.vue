<script setup>
// Facebook campaign-form coupons: which code went to which customer, whether
// WhatsApp delivered it, and whether a store used it (the store types the code
// in the deal's Coupon Code field in Zoho; ORM checks every hour).
import { ref, computed } from 'vue';
import { useI18n } from 'vue-i18n';

const props = defineProps({
  coupons: { type: Object, default: () => ({}) },
  settings: { type: Object, default: () => ({}) },
});
const { t } = useI18n();
const query = ref('');

const rows = computed(() => {
  const q = query.value.trim().toLowerCase();
  const list = props.coupons?.coupons || [];
  if (!q) return list;
  return list.filter(c =>
    [c.code, c.customer, c.phone, c.deal_no, c.owner, c.redeemed_by]
      .join(' ')
      .toLowerCase()
      .includes(q)
  );
});

const day = iso => {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? '' : d.toLocaleDateString();
};
const expired = c => !c.redeemed_deal_id && new Date(c.valid_till) < new Date();
const deliveryTone = s =>
  ({
    read: 'bg-n-teal-3 text-n-teal-11',
    delivered: 'bg-n-teal-3 text-n-teal-11',
    failed: 'bg-n-ruby-3 text-n-ruby-11',
  })[s] || 'bg-n-alpha-2 text-n-slate-11';
const delivery = c =>
  c.status === 'failed' ? 'failed' : c.whatsapp_status || c.status;

function download() {
  const head = [
    'Code',
    'Customer',
    'Phone',
    'Deal',
    'Owner',
    'Sent',
    'Valid till',
    'WhatsApp',
    'Used on deal',
    'Used by',
    'Note',
  ];
  const cell = v => `"${String(v ?? '').replace(/"/g, '""')}"`;
  const lines = rows.value.map(c =>
    [
      c.code,
      c.customer,
      c.phone ? `+${c.phone}` : '',
      c.deal_no || c.deal_id,
      c.owner,
      day(c.assigned_at),
      day(c.valid_till),
      delivery(c),
      c.redeemed_deal_no || c.redeemed_deal_id,
      c.redeemed_by,
      [c.redeemed_note, c.detail].filter(Boolean).join('; '),
    ]
      .map(cell)
      .join(',')
  );
  const blob = new Blob([[head.join(','), ...lines].join('\n')], {
    type: 'text/csv',
  });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'fb-campaign-coupons.csv';
  a.click();
  URL.revokeObjectURL(a.href);
}
</script>

<template>
  <div class="flex flex-col gap-3">
    <p class="text-sm text-n-slate-11">
      {{
        t('CRM_AUTOMATION_CONFIG.COUPONS.HINT', {
          prefix: settings.prefix || 'FACEBOOK',
          start: settings.start ?? 100,
          days: settings.valid_days || 30,
        })
      }}
    </p>
    <div class="flex flex-wrap items-center gap-3">
      <span class="text-sm text-n-slate-12">
        {{
          t('CRM_AUTOMATION_CONFIG.COUPONS.SUMMARY', {
            total: coupons.total || 0,
            used: coupons.redeemed || 0,
          })
        }}
      </span>
      <input
        v-model="query"
        type="text"
        :placeholder="t('CRM_AUTOMATION_CONFIG.COUPONS.SEARCH')"
        class="flex-1 min-w-[12rem] px-3 py-1.5 text-sm border rounded-lg border-n-weak bg-n-alpha-black-2 text-n-slate-12"
      />
      <button
        type="button"
        class="px-3 py-1.5 text-sm border rounded-lg border-n-weak text-n-slate-12 hover:bg-n-alpha-2 disabled:opacity-60"
        :disabled="!rows.length"
        @click="download"
      >
        {{ t('CRM_AUTOMATION_CONFIG.COUPONS.DOWNLOAD') }}
      </button>
    </div>
    <p v-if="!rows.length" class="text-sm text-n-slate-11">
      {{ t('CRM_AUTOMATION_CONFIG.COUPONS.EMPTY') }}
    </p>
    <div v-else class="overflow-x-auto border rounded-xl border-n-weak">
      <table class="min-w-full text-sm">
        <thead class="bg-n-alpha-1 text-n-slate-11">
          <tr>
            <th class="px-3 py-2 font-medium text-left">
              {{ t('CRM_AUTOMATION_CONFIG.COUPONS.CODE') }}
            </th>
            <th class="px-3 py-2 font-medium text-left">
              {{ t('CRM_AUTOMATION_CONFIG.COUPONS.CUSTOMER') }}
            </th>
            <th class="px-3 py-2 font-medium text-left">
              {{ t('CRM_AUTOMATION_CONFIG.COUPONS.DEAL') }}
            </th>
            <th class="px-3 py-2 font-medium text-left">
              {{ t('CRM_AUTOMATION_CONFIG.COUPONS.SENT') }}
            </th>
            <th class="px-3 py-2 font-medium text-left">
              {{ t('CRM_AUTOMATION_CONFIG.COUPONS.WHATSAPP') }}
            </th>
            <th class="px-3 py-2 font-medium text-left">
              {{ t('CRM_AUTOMATION_CONFIG.COUPONS.USED') }}
            </th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="c in rows"
            :key="c.code"
            class="border-t border-n-weak text-n-slate-12"
          >
            <td class="px-3 py-2 font-mono text-xs">{{ c.code }}</td>
            <td class="px-3 py-2 text-xs">
              <div>{{ c.customer || '—' }}</div>
              <div class="font-mono text-n-slate-11">
                {{ c.phone ? `+${c.phone}` : '' }}
              </div>
            </td>
            <td class="px-3 py-2 text-xs">
              <a
                v-if="c.deal_url"
                :href="c.deal_url"
                target="_blank"
                rel="noopener noreferrer"
                class="text-n-brand"
              >
                {{ c.deal_no || c.deal_id }}
              </a>
              <div class="text-n-slate-11">{{ c.owner }}</div>
            </td>
            <td class="px-3 py-2 text-xs whitespace-nowrap">
              <div>{{ day(c.assigned_at) }}</div>
              <div :class="expired(c) ? 'text-n-ruby-11' : 'text-n-slate-11'">
                {{
                  t('CRM_AUTOMATION_CONFIG.COUPONS.VALID_TILL', {
                    date: day(c.valid_till),
                  })
                }}
              </div>
            </td>
            <td class="px-3 py-2 text-xs">
              <span
                class="px-2 py-0.5 rounded-full"
                :class="deliveryTone(delivery(c))"
              >
                {{ delivery(c) }}
              </span>
              <div v-if="c.detail" class="mt-1 text-n-slate-11">
                {{ c.detail }}
              </div>
            </td>
            <td class="px-3 py-2 text-xs">
              <template v-if="c.redeemed_deal_id">
                <a
                  :href="c.redeemed_deal_url"
                  target="_blank"
                  rel="noopener noreferrer"
                  class="text-n-teal-11"
                >
                  {{
                    t('CRM_AUTOMATION_CONFIG.COUPONS.USED_ON', {
                      deal: c.redeemed_deal_no || c.redeemed_deal_id,
                    })
                  }}
                </a>
                <div class="text-n-slate-11">{{ c.redeemed_by }}</div>
                <div v-if="c.redeemed_note" class="text-n-amber-11">
                  {{ c.redeemed_note }}
                </div>
              </template>
              <span v-else class="text-n-slate-11">
                {{ t('CRM_AUTOMATION_CONFIG.COUPONS.NOT_USED') }}
              </span>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>
