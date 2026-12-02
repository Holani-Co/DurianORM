<script setup>
import { useAlert } from 'dashboard/composables';
import AddCanned from './AddCanned.vue';
import EditCanned from './EditCanned.vue';
import ChannelFilterTabs from './ChannelFilterTabs.vue';
import ReviewSubFilters from './ReviewSubFilters.vue';
import SettingsLayout from '../SettingsLayout.vue';
import BaseSettingsHeader from '../components/BaseSettingsHeader.vue';
import {
  parseShortCode,
  parseReviewCode,
  channelMeta,
} from 'dashboard/helper/templateTaxonomy';
import { downloadCsvFile } from 'dashboard/helper/downloadHelper';
import format from 'date-fns/format';
import { computed, onMounted, ref, watch, defineOptions } from 'vue';
import { useI18n } from 'vue-i18n';
import { useStoreGetters, useStore } from 'dashboard/composables/store';
import { picoSearch } from '@scmmishra/pico-search';
import { useMessageFormatter } from 'shared/composables/useMessageFormatter';

import Button from 'dashboard/components-next/button/Button.vue';
import Icon from 'dashboard/components-next/icon/Icon.vue';
import {
  BaseTable,
  BaseTableRow,
  BaseTableCell,
} from 'dashboard/components-next/table';

defineOptions({
  name: 'CannedResponseSettings',
});

const getters = useStoreGetters();
const store = useStore();
const { t } = useI18n();

const { getPlainText } = useMessageFormatter();

const showAddPopup = ref(false);
const loading = ref({});
const showEditPopup = ref(false);
const showDeleteConfirmationPopup = ref(false);
const activeResponse = ref({});
const cannedResponseAPI = ref({ message: '' });

const sortOrder = ref('asc');
const searchQuery = ref('');
const selectedChannel = ref('all');
const selectedVertical = ref('all');
const selectedCategory = ref('all');

// Leaving/entering a channel tab clears the review sub-filters so a stale
// vertical/category can't hide rows on another tab.
watch(selectedChannel, () => {
  selectedVertical.value = 'all';
  selectedCategory.value = 'all';
});

const records = computed(() =>
  getters.getSortedCannedResponses.value(sortOrder.value)
);

// Narrow by the selected channel (derived from each short_code's prefix),
// then apply the existing free-text search on top.
const channelRecords = computed(() => {
  if (selectedChannel.value === 'all') return records.value;
  return records.value.filter(
    r => parseShortCode(r.short_code || '').channel === selectedChannel.value
  );
});

// On the Google Reviews tab, narrow further by vertical + category (both derived
// from the short_code). A no-op on every other channel.
const reviewFilteredRecords = computed(() => {
  if (selectedChannel.value !== 'review') return channelRecords.value;
  return channelRecords.value.filter(r => {
    const { vertical, category } = parseReviewCode(r.short_code || '');
    if (
      selectedVertical.value !== 'all' &&
      vertical !== selectedVertical.value
    ) {
      return false;
    }
    if (
      selectedCategory.value !== 'all' &&
      category !== selectedCategory.value
    ) {
      return false;
    }
    return true;
  });
});

const filteredRecords = computed(() => {
  const query = searchQuery.value.trim();
  if (!query) return reviewFilteredRecords.value;
  return picoSearch(reviewFilteredRecords.value, query, [
    { name: 'short_code', weight: 4 },
    'content',
  ]);
});
const uiFlags = computed(() => getters.getUIFlags.value);

const deleteConfirmText = computed(
  () =>
    `${t('CANNED_MGMT.DELETE.CONFIRM.YES')} ${activeResponse.value.short_code}`
);

const deleteRejectText = computed(
  () =>
    `${t('CANNED_MGMT.DELETE.CONFIRM.NO')} ${activeResponse.value.short_code}`
);

const deleteMessage = computed(() => {
  return ` ${activeResponse.value.short_code} ? `;
});

const toggleSort = () => {
  sortOrder.value = sortOrder.value === 'asc' ? 'desc' : 'asc';
};

const fetchCannedResponses = async () => {
  try {
    await store.dispatch('getCannedResponse');
  } catch (error) {
    // Ignore Error
  }
};

onMounted(() => {
  fetchCannedResponses();
});

const showAlertMessage = message => {
  loading[activeResponse.value.id] = false;
  activeResponse.value = {};
  cannedResponseAPI.value.message = message;
  useAlert(message);
};

const openAddPopup = () => {
  showAddPopup.value = true;
};
const hideAddPopup = () => {
  showAddPopup.value = false;
};

const openEditPopup = response => {
  showEditPopup.value = true;
  activeResponse.value = response;
};
const hideEditPopup = () => {
  showEditPopup.value = false;
};

const openDeletePopup = response => {
  showDeleteConfirmationPopup.value = true;
  activeResponse.value = response;
};

const closeDeletePopup = () => {
  showDeleteConfirmationPopup.value = false;
};

const deleteCannedResponse = async id => {
  try {
    await store.dispatch('deleteCannedResponse', id);
    showAlertMessage(t('CANNED_MGMT.DELETE.API.SUCCESS_MESSAGE'));
  } catch (error) {
    const errorMessage =
      error?.message || t('CANNED_MGMT.DELETE.API.ERROR_MESSAGE');
    showAlertMessage(errorMessage);
  }
};

const confirmDeletion = () => {
  loading[activeResponse.value.id] = true;
  closeDeletePopup();
  deleteCannedResponse(activeResponse.value.id);
};

// ISS-234: download the canned responses on screen (the selected tab, filters
// and search; "All" = every one) with when each was created and last updated.
const csvCell = value => `"${String(value ?? '').replace(/"/g, '""')}"`;
const csvDate = iso =>
  iso ? format(new Date(iso), 'dd MMM yyyy, hh:mm a') : '';

const downloadCannedResponses = () => {
  const head = [
    t('CANNED_MGMT.DOWNLOAD.SHORT_CODE'),
    t('CANNED_MGMT.DOWNLOAD.CHANNEL'),
    t('CANNED_MGMT.DOWNLOAD.CONTENT'),
    t('CANNED_MGMT.DOWNLOAD.CREATED'),
    t('CANNED_MGMT.DOWNLOAD.UPDATED'),
  ];
  const rows = filteredRecords.value.map(r =>
    [
      r.short_code,
      channelMeta(parseShortCode(r.short_code || '').channel).label,
      r.content,
      csvDate(r.created_at),
      csvDate(r.updated_at),
    ]
      .map(csvCell)
      .join(',')
  );
  // The byte-order mark makes Excel read emoji and ₹ correctly.
  const csv = `\uFEFF${[head.map(csvCell).join(','), ...rows].join('\r\n')}`;
  downloadCsvFile(
    `canned-responses-${format(new Date(), 'dd-MM-yyyy')}.csv`,
    csv
  );
};

const tableHeaders = computed(() => {
  return [
    t('CANNED_MGMT.LIST.TABLE_HEADER.SHORT_CODE'),
    t('CANNED_MGMT.LIST.TABLE_HEADER.ACTIONS'),
  ];
});
</script>

<template>
  <SettingsLayout
    :is-loading="uiFlags.fetchingList"
    :loading-message="$t('CANNED_MGMT.LOADING')"
    :no-records-found="!records.length"
    :no-records-message="$t('CANNED_MGMT.LIST.404')"
  >
    <template #header>
      <BaseSettingsHeader
        v-model:search-query="searchQuery"
        :title="$t('CANNED_MGMT.HEADER')"
        :description="$t('CANNED_MGMT.DESCRIPTION')"
        :link-text="$t('CANNED_MGMT.LEARN_MORE')"
        :search-placeholder="$t('CANNED_MGMT.SEARCH_PLACEHOLDER')"
        feature-name="canned_responses"
      >
        <template v-if="records?.length" #count>
          <span class="text-body-main text-n-slate-11">
            {{ $t('CANNED_MGMT.COUNT', { n: records.length }) }}
          </span>
        </template>
        <template #actions>
          <Button
            v-if="records.length"
            v-tooltip.top="$t('CANNED_MGMT.DOWNLOAD.TOOLTIP')"
            :label="$t('CANNED_MGMT.DOWNLOAD.BUTTON')"
            icon="i-lucide-download"
            size="sm"
            slate
            faded
            :disabled="!filteredRecords.length"
            @click="downloadCannedResponses"
          />
          <Button
            :label="$t('CANNED_MGMT.HEADER_BTN_TXT')"
            size="sm"
            @click="openAddPopup"
          />
        </template>
      </BaseSettingsHeader>
    </template>

    <template #body>
      <ChannelFilterTabs
        v-if="records.length"
        v-model="selectedChannel"
        :records="records"
      />
      <ReviewSubFilters
        v-if="selectedChannel === 'review'"
        v-model:vertical="selectedVertical"
        v-model:category="selectedCategory"
        :records="channelRecords"
      />
      <BaseTable
        :headers="tableHeaders"
        :items="filteredRecords"
        :no-data-message="
          !records.length
            ? $t('CANNED_MGMT.LIST.404')
            : searchQuery
              ? $t('CANNED_MGMT.NO_RESULTS')
              : ''
        "
      >
        <template #header-0>
          <button
            class="flex items-center gap-2 p-0 cursor-pointer"
            @click="toggleSort"
          >
            <span class="mb-0">
              {{ tableHeaders[0] }}
            </span>
            <Icon
              class="size-5 text-n-slate-11 flex-shrink-0"
              :icon="
                sortOrder === 'desc'
                  ? 'i-woot-sort-descending'
                  : 'i-woot-sort-ascending'
              "
            />
          </button>
        </template>
        <template #header-1>
          {{ tableHeaders[1] }}
        </template>

        <template #row="{ items }">
          <BaseTableRow
            v-for="cannedItem in items"
            :key="cannedItem.short_code"
            :item="cannedItem"
          >
            <template #default>
              <BaseTableCell class="max-w-0">
                <div class="flex flex-col gap-2 min-w-0">
                  <span class="text-heading-3 text-n-slate-12 truncate block">
                    {{ cannedItem.short_code }}
                  </span>
                  <p class="text-body-main text-n-slate-11 line-clamp-5">
                    {{ getPlainText(cannedItem.content) }}
                  </p>
                </div>
              </BaseTableCell>

              <BaseTableCell align="end" class="w-24">
                <div class="flex gap-3 justify-end flex-shrink-0">
                  <Button
                    v-tooltip.top="$t('CANNED_MGMT.EDIT.BUTTON_TEXT')"
                    icon="i-woot-edit-pen"
                    slate
                    sm
                    @click="openEditPopup(cannedItem)"
                  />
                  <Button
                    v-tooltip.top="$t('CANNED_MGMT.DELETE.BUTTON_TEXT')"
                    icon="i-woot-bin"
                    slate
                    sm
                    class="hover:enabled:text-n-ruby-11 hover:enabled:bg-n-ruby-2"
                    :is-loading="loading[cannedItem.id]"
                    @click="openDeletePopup(cannedItem)"
                  />
                </div>
              </BaseTableCell>
            </template>
          </BaseTableRow>
        </template>
      </BaseTable>
    </template>
    <woot-modal v-model:show="showAddPopup" :on-close="hideAddPopup">
      <AddCanned :on-close="hideAddPopup" />
    </woot-modal>

    <woot-modal v-model:show="showEditPopup" :on-close="hideEditPopup">
      <EditCanned
        v-if="showEditPopup"
        :id="activeResponse.id"
        :edshort-code="activeResponse.short_code"
        :edcontent="activeResponse.content"
        :on-close="hideEditPopup"
      />
    </woot-modal>

    <woot-delete-modal
      v-model:show="showDeleteConfirmationPopup"
      :on-close="closeDeletePopup"
      :on-confirm="confirmDeletion"
      :title="$t('CANNED_MGMT.DELETE.CONFIRM.TITLE')"
      :message="$t('CANNED_MGMT.DELETE.CONFIRM.MESSAGE')"
      :message-value="deleteMessage"
      :confirm-text="deleteConfirmText"
      :reject-text="deleteRejectText"
    />
  </SettingsLayout>
</template>
