<script setup>
// Durian — Campaign Chats (ISS-944): the WhatsApp chats opened by a new CRM deal,
// counted per campaign (Zoho lead source), with an Excel of the conversation IDs
// for one campaign or all of them.
import { ref, computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { useMapGetter } from 'dashboard/composables/store';
import { useAlert } from 'dashboard/composables';
import ReportHeader from './components/ReportHeader.vue';
import ReportFilters from './components/ReportFilters.vue';

const { t } = useI18n();
const accountId = useMapGetter('getCurrentAccountId');
const axios = window.axios;

const COUNTS = ['chats', 'replied', 'auto_resolved', 'resolved', 'open'];
const COUNT_LABELS = computed(() => ({
  chats: t('CAMPAIGN_CHATS_REPORTS.CHATS'),
  replied: t('CAMPAIGN_CHATS_REPORTS.REPLIED'),
  auto_resolved: t('CAMPAIGN_CHATS_REPORTS.AUTO_RESOLVED'),
  resolved: t('CAMPAIGN_CHATS_REPORTS.RESOLVED'),
  open: t('CAMPAIGN_CHATS_REPORTS.OPEN'),
}));

const range = ref({ from: 0, to: 0 });
const campaigns = ref([]);
const totals = ref({});
const loading = ref(false);
// The campaign being downloaded; '' = all of them, null = none.
const downloading = ref(null);

const url = computed(
  () => `/api/v1/accounts/${accountId.value}/orm_exports/campaign_chats`
);
const period = computed(() => ({
  since: range.value.from,
  until: range.value.to,
}));
const tooLong = computed(
  () => range.value.to - range.value.from > 93 * 24 * 60 * 60
);

const load = async () => {
  campaigns.value = [];
  if (!range.value.from || tooLong.value) return;
  const requested = range.value;
  loading.value = true;
  try {
    const { data } = await axios.get(url.value, { params: period.value });
    if (requested !== range.value) return;
    campaigns.value = data.campaigns;
    totals.value = data.totals;
  } catch {
    useAlert(t('CAMPAIGN_CHATS_REPORTS.ERROR'));
  } finally {
    if (requested === range.value) loading.value = false;
  }
};

const onFilterChange = ({ from, to }) => {
  range.value = { from, to };
  load();
};

const download = async campaign => {
  if (downloading.value !== null) return;
  downloading.value = campaign;
  try {
    const { data } = await axios.get(url.value, {
      params: { ...period.value, campaign, file_format: 'xlsx' },
      responseType: 'blob',
    });
    const name = (campaign || 'all').toLowerCase().replace(/[^a-z0-9]+/g, '-');
    const link = document.createElement('a');
    link.href = URL.createObjectURL(data);
    link.download = `durian-campaign-chats-${name}-${new Date().toISOString().slice(0, 10)}.xlsx`;
    link.click();
    URL.revokeObjectURL(link.href);
  } catch {
    useAlert(t('CAMPAIGN_CHATS_REPORTS.ERROR'));
  } finally {
    downloading.value = null;
  }
};
</script>

<template>
  <ReportHeader :header-title="$t('CAMPAIGN_CHATS_REPORTS.HEADER')" />
  <div class="flex flex-col gap-4">
    <p class="text-sm text-n-slate-11">
      {{ $t('CAMPAIGN_CHATS_REPORTS.DESCRIPTION') }}
    </p>
    <ReportFilters
      :show-entity-filter="false"
      :show-group-by="false"
      :show-business-hours="false"
      @filter-change="onFilterChange"
    />

    <p v-if="tooLong" class="text-sm text-n-ruby-11">
      {{ $t('CAMPAIGN_CHATS_REPORTS.TOO_LONG') }}
    </p>
    <p v-else-if="loading" class="text-sm text-n-slate-11">
      {{ $t('CAMPAIGN_CHATS_REPORTS.LOADING') }}
    </p>
    <p v-else-if="!campaigns.length" class="text-sm text-n-slate-11">
      {{ $t('CAMPAIGN_CHATS_REPORTS.EMPTY') }}
    </p>
    <template v-else>
      <div>
        <button
          type="button"
          class="flex items-center gap-1.5 px-4 py-2 text-sm font-medium text-white rounded-lg bg-n-brand hover:opacity-90 disabled:opacity-50 disabled:cursor-not-allowed"
          :disabled="downloading !== null"
          @click="download('')"
        >
          <span
            class="size-4"
            :class="
              downloading === ''
                ? 'i-lucide-loader-2 animate-spin'
                : 'i-lucide-download'
            "
          />
          {{
            downloading === ''
              ? $t('CAMPAIGN_CHATS_REPORTS.DOWNLOADING')
              : $t('CAMPAIGN_CHATS_REPORTS.DOWNLOAD_ALL')
          }}
        </button>
      </div>
      <div class="overflow-x-auto border rounded-xl border-n-weak">
        <table class="w-full text-sm text-n-slate-12">
          <thead>
            <tr class="text-left border-b border-n-weak text-n-slate-11">
              <th class="px-4 py-3 font-medium">
                {{ $t('CAMPAIGN_CHATS_REPORTS.CAMPAIGN') }}
              </th>
              <th
                v-for="count in COUNTS"
                :key="count"
                class="px-4 py-3 font-medium text-right"
              >
                {{ COUNT_LABELS[count] }}
              </th>
              <th class="px-4 py-3" />
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="line in campaigns"
              :key="line.campaign"
              class="border-b border-n-weak"
            >
              <td class="px-4 py-3 font-medium">{{ line.campaign }}</td>
              <td
                v-for="count in COUNTS"
                :key="count"
                class="px-4 py-3 text-right tabular-nums"
              >
                {{ line[count] }}
              </td>
              <td class="px-4 py-3 text-right">
                <button
                  type="button"
                  class="inline-flex items-center gap-1.5 font-medium text-n-blue-11 hover:underline disabled:opacity-50"
                  :disabled="downloading !== null"
                  @click="download(line.campaign)"
                >
                  <span
                    class="size-4"
                    :class="
                      downloading === line.campaign
                        ? 'i-lucide-loader-2 animate-spin'
                        : 'i-lucide-download'
                    "
                  />
                  {{ $t('CAMPAIGN_CHATS_REPORTS.DOWNLOAD') }}
                </button>
              </td>
            </tr>
          </tbody>
          <tfoot>
            <tr class="font-medium">
              <td class="px-4 py-3">
                {{ $t('CAMPAIGN_CHATS_REPORTS.TOTAL') }}
              </td>
              <td
                v-for="count in COUNTS"
                :key="count"
                class="px-4 py-3 text-right tabular-nums"
              >
                {{ totals[count] }}
              </td>
              <td />
            </tr>
          </tfoot>
        </table>
      </div>
    </template>
  </div>
</template>
