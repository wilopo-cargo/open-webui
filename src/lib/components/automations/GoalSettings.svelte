<script lang="ts">
	import { getContext } from 'svelte';
	import Switch from '$lib/components/common/Switch.svelte';
	import type i18nType from '$lib/i18n';

	const i18n: typeof i18nType = getContext('i18n');

	export let goal = false;
	export let supported: boolean;
	export let readonly = false;
	export let error = '';

	$: error =
		goal && !supported
			? $i18n.t('To save, turn off Goal mode or enable “{{setting}}” for a chat destination.', {
					setting: $i18n.t('Start each run in new chat')
				})
			: '';
</script>

<div class="py-1 text-xs">
	<div class="flex items-center gap-2 text-base-700 dark:text-base-300">
		<span>{$i18n.t('Goal mode')}</span>
		<Switch
			state={goal}
			disabled={readonly || (!supported && !goal)}
			ariaLabel={$i18n.t('Goal mode')}
			on:change={(event) => (goal = event.detail)}
		/>
	</div>
	<p class="mt-1 text-base-500 dark:text-base-400" aria-live="polite">
		{error ||
			(supported
				? $i18n.t('Keep working across turns until the task in the prompt is done.')
				: $i18n.t('Goal mode requires a new chat for each run.'))}
	</p>
</div>
