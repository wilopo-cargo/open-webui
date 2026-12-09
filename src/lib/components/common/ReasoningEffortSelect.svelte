<script module lang="ts">
	import type { i18n as I18n } from 'i18next';

	export const reasoningEffortOptions = (i18n: I18n, current: string | null) => {
		const options: { value: string | null; label: string }[] = [
			{ value: null, label: i18n.t('Default') },
			{ value: 'low', label: i18n.t('Low') },
			{ value: 'medium', label: i18n.t('Medium') },
			{ value: 'high', label: i18n.t('High') },
			{ value: 'xhigh', label: i18n.t('Extra high') }
		];
		if (current !== null && !options.some(({ value }) => value === current)) {
			options.push({ value: current, label: current });
		}
		return options;
	};
</script>

<script lang="ts">
	import { getContext } from 'svelte';
	import type { Writable } from 'svelte/store';

	const i18n = getContext<Writable<I18n>>('i18n');

	export let id: string | undefined = undefined;
	export let value: string | null = null;
	export let disabled = false;
	export let onChange: (value: string | null) => void;
</script>

<select
	{id}
	{disabled}
	aria-label={$i18n.t('settings.personal.general.parameters.reasoningEffort.label')}
	class="max-w-full rounded-sm bg-transparent px-1 py-0.5 text-xs font-normal text-base-900 focus-visible:outline-2 dark:text-base-100"
	bind:value={() => value, (effort) => onChange(effort)}
>
	{#each reasoningEffortOptions($i18n, value) as option (option.value)}
		<option value={option.value}>{option.label}</option>
	{/each}
</select>
