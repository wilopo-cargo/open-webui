<script lang="ts">
	import { getContext } from 'svelte';
	import type { AppRole } from '$lib/apis/sites';
	import Dropdown from '$lib/components/common/Dropdown.svelte';
	import DropdownMenu from '$lib/components/common/DropdownMenu.svelte';
	import Tooltip from '$lib/components/common/Tooltip.svelte';
	import EllipsisHorizontal from '$lib/components/icons/EllipsisHorizontal.svelte';

	export let title: string;
	export let role: AppRole;
	export let triggerId: string;
	export let onDetails: () => void;
	export let onUpgrade: () => void;
	export let onManage: (trigger: HTMLButtonElement) => void;

	const i18n = getContext<typeof import('$lib/i18n').default>('i18n');
	let show = false;
	let dropdown: Dropdown;
	let trigger: HTMLButtonElement;

	function select(handler: () => void) {
		dropdown.close();
		trigger.focus();
		handler();
	}
</script>

<Dropdown bind:this={dropdown} bind:show>
	<Tooltip content={$i18n.t('More')}>
		<button
			bind:this={trigger}
			id={triggerId}
			type="button"
			class="focus-ring flex size-9 items-center justify-center rounded-lg hover:bg-base-100 dark:hover:bg-base-800"
			aria-label={`${$i18n.t('More')}: ${title}`}
			aria-haspopup="menu"
			aria-expanded={show}
			on:click|stopPropagation={() => (show ? dropdown.close() : dropdown.openWithFocus())}
		>
			<EllipsisHorizontal className="size-5" />
		</button>
	</Tooltip>
	<div slot="content">
		<DropdownMenu className="min-w-[10.625rem]">
			<button type="button" on:click={() => select(onDetails)}>{$i18n.t('App details')}</button>
			{#if role === 'owner'}
				<button type="button" on:click={() => select(() => onManage(trigger))}>
					{$i18n.t('Manage access')}
				</button>
			{:else if role === 'viewer'}
				<button type="button" on:click={() => select(onUpgrade)}>
					{$i18n.t('Request editor access')}
				</button>
			{/if}
		</DropdownMenu>
	</div>
</Dropdown>
