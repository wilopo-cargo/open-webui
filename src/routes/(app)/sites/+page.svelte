<script lang="ts">
	import { onMount } from 'svelte';
	import { goto } from '$app/navigation';
	import { config, user } from '$lib/stores';
	import AppCatalog from '$lib/components/sites/AppCatalog.svelte';

	let mounted = false;
	$: enabled = $config?.features?.enable_sites_catalog ?? false;
	$: if (mounted && !enabled) void goto('/', { replaceState: true });
	onMount(() => {
		mounted = true;
	});
</script>

{#if enabled && $user}
	{#key `${$user.id}:${$user.email}`}
		<AppCatalog />
	{/key}
{/if}
