<script lang="ts">
	import { getContext } from 'svelte';
	import SubscriptionConnections from '$lib/components/SubscriptionConnections.svelte';

	const i18n = getContext<typeof import('$lib/i18n').default>('i18n');
</script>

<div
	id="tab-connections"
	role="tabpanel"
	aria-label={$i18n.t('Connections')}
	class="h-full min-h-0 overflow-y-auto scrollbar-hover pr-1.5"
>
	<h2 class="text-sm font-medium text-base-900 dark:text-base-0">
		{$i18n.t('Connections')}
	</h2>
	<SubscriptionConnections />
</div>
