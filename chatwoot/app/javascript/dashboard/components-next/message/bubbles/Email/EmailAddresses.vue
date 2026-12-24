<script setup>
defineProps({
  addresses: { type: Array, default: () => [] },
});
</script>

<template>
  <span>
    <template v-for="(address, index) in addresses" :key="address">
      <template v-if="index">{{ ', ' }}</template>
      <a :href="`mailto:${address}`" class="underline underline-offset-2">
        {{ address }}
      </a>
    </template>
  </span>
</template>
