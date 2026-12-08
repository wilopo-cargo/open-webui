<script lang="ts">
	import { getContext } from 'svelte';
	import type { AutomationData } from '$lib/apis/automations';
	import Switch from '$lib/components/common/Switch.svelte';
	import Textarea from '$lib/components/common/Textarea.svelte';
	import type i18nType from '$lib/i18n';

	const i18n: typeof i18nType = getContext('i18n');
	const turnOptions = Array.from({ length: 19 }, (_, index) => index + 2);
	const criteriaPattern = /^.{1,4000}$/su;

	export let goal: AutomationData['goal'] = null;
	export let supported: boolean;
	export let readonly = false;
	export let error = '';

	$: destinationError =
		goal && !supported
			? $i18n.t('To save, turn off Goal mode or enable “{{setting}}” for a chat destination.', {
					setting: $i18n.t('Start each run in new chat')
				})
			: '';
	$: error =
		destinationError ||
		(goal && !criteriaPattern.test(goal.criteria.trim())
			? $i18n.t('Completion criteria must be 1 to 4,000 characters.')
			: '');
</script>

<div class="py-1 text-xs">
	<div class="flex items-center gap-2 text-base-700 dark:text-base-300">
		<span>{$i18n.t('Goal mode')}</span>
		<Switch
			state={!!goal}
			disabled={readonly || (!supported && !goal)}
			ariaLabel={$i18n.t('Goal mode')}
			on:change={(event) => (goal = event.detail ? { criteria: '', max_turns: 4 } : null)}
		/>
	</div>
	<p class="mt-1 text-base-500 dark:text-base-400" aria-live="polite">
		{destinationError ||
			(supported
				? $i18n.t('Run until the completion criteria are met or the turn limit is reached.')
				: $i18n.t('Goal mode requires a new chat for each run.'))}
	</p>
	{#if goal}
		<div class="mt-2 space-y-1 text-base-700 dark:text-base-300">
			<div>{$i18n.t('Completion criteria')}</div>
			<Textarea
				bind:value={goal.criteria}
				ariaLabel={$i18n.t('Completion criteria')}
				{readonly}
				rows={2}
				maxSize={128}
				className="focus-ring w-full resize-none rounded-lg bg-base-50 px-2 py-1.5 text-xs dark:bg-base-850"
			/>
			<label class="flex items-center gap-2">
				<span>{$i18n.t('Maximum turns')}</span>
				<select
					bind:value={goal.max_turns}
					disabled={readonly}
					class="focus-ring rounded-lg bg-base-50 px-2 py-1 dark:bg-base-850"
				>
					{#each turnOptions as turns (turns)}
						<option value={turns}>{turns}</option>
					{/each}
				</select>
			</label>
		</div>
	{/if}
</div>
