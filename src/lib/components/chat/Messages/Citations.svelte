<script lang="ts">
	import { getContext } from 'svelte';
	import { embed, showTabs, showEmbeds } from '$lib/stores';
	import { decodeString, isValidHttpUrl } from '$lib/utils';
	import {
		getCitations,
		getCitedPassages,
		getClaimSpans,
		getParagraphIds,
		getQuoteSelector,
		type CitedSpan
	} from '$lib/utils/citations';

	import CitationModal from './Citations/CitationModal.svelte';

	const i18n = getContext('i18n');

	export let id = '';
	export let chatId = '';

	export let sources = [];
	export let readOnly = false;

	let citations = [];
	let showPercentage = false;
	let showRelevance = true;

	let citationModal = null;

	let showCitations = false;
	let showCitationModal = false;

	let selectedCitation: any = null;
	function getV3SourceUrl(document: unknown) {
		if (typeof document !== 'string') return undefined;
		const match = document.match(
			/^\s*#[^\r\n]+\r?\n\r?\nSource:\s*(https:\/\/sites\.google\.com\/wilopocargo\.id\/wilopo-v3-manual\/[^\s<>"']+)\s*(?:\r?\n|$)/
		);
		return match?.[1] && isValidHttpUrl(match[1]) ? match[1] : undefined;
	}

	const getCitationUrl = (citation: any) => {
		if (isValidHttpUrl(citation.id)) return citation.id;

		for (const [index, document] of citation.document.entries()) {
			const metadata = citation.metadata[index];
			const url =
				[
					metadata?.url,
					metadata?.source_url,
					metadata?.sourceUrl,
					metadata?.source,
					citation.source?.url,
					citation.source?.source_url
				].find((value) => typeof value === 'string' && isValidHttpUrl(value)) ??
				getV3SourceUrl(document);
			if (url) return url;
		}
	};

	const citationLabel = (citation: any) =>
		`${citation.number} ${decodeString(citation.source?.name ?? citation.title)}`;

	// claim is the answer text the citation follows
	export const showSourceModal = (sourceId, claim = '') => {
		// "2#page", "2#3,2#4" and 2 all name citation number 2
		const number = typeof sourceId === 'string' ? parseInt(sourceId.split('#')[0]) : sourceId;
		const citation = citations.find((citation) => citation.number === number);
		if (citation) openCitation(citation, sourceId, claim);
	};

	const openCitation = (citation, sourceId, claim = '') => {
		console.log('Showing citation modal for:', citation);

		// A cited file opens beside the chat, at the cited page when one is known. Web pages,
		// and files that cannot be previewed, show their retrieved text in the popup.
		// [1#3][1#4] points at those paragraphs; plain [1] at the whole source
		const paragraphIds = typeof sourceId === 'string' ? getParagraphIds(sourceId.split(',')) : [];
		const cited = getCitedPassages(citation, paragraphIds);
		const spans: CitedSpan[] = cited.length
			? cited
			: (citation.document ?? []).map((document: string, i: number) => ({
					document,
					start: 0,
					end: document.length,
					metadata: citation.metadata?.[i],
					distance: citation.distances?.[i]
				}));
		const fileSpans = spans.filter(
			(span) => span.metadata?.file_id === spans[0]?.metadata?.file_id
		);
		// The sentences that match the claim are marked alone. Without any, the cited text is marked,
		// except for plain [1] on a source with numbered paragraphs: that cites it as a whole.
		const claimed = claim ? getClaimSpans(claim, fileSpans) : [];
		const wholeSource =
			typeof sourceId === 'string' &&
			!cited.length &&
			(citation.paragraphs ?? []).some((paragraphs: any[]) => paragraphs?.length);
		const marked = claimed.length ? claimed : wholeSource ? [] : fileSpans;
		const metadata = (marked[0] ?? spans[0])?.metadata ?? citation.metadata?.[0];
		const fileName = String(metadata?.name ?? citation.source?.name ?? '');
		if (
			!readOnly &&
			metadata?.file_id &&
			!metadata.external &&
			!['note', 'chat'].includes(citation.source?.type) &&
			!isValidHttpUrl(fileName) &&
			!/\.(doc|ppt|odt|ods|odp|rtf|epub|msg)$/i.test(fileName)
		) {
			showTabs.set(true);
			showEmbeds.set(true);
			embed.set({
				file: {
					id: metadata.file_id,
					page: marked.length && Number.isInteger(metadata.page) ? metadata.page + 1 : null,
					// The marked passages of this file, each with its page and relevance
					passages: marked.map((span) => ({
						selector: getQuoteSelector(span),
						page: Number.isInteger(span.metadata?.page) ? span.metadata.page + 1 : null,
						distance: showRelevance ? span.distance : undefined
					})),
					showPercentage
				},
				title: fileName,
				chatId: chatId
			});
			return;
		}

		if (citation.source?.embed_url) {
			const embedUrl = citation.source.embed_url;
			// The embed panel renders anything it cannot read as a URL as raw HTML
			if (typeof embedUrl === 'string' && (isValidHttpUrl(embedUrl) || embedUrl.startsWith('//'))) {
				if (readOnly) {
					// Open in new tab if readOnly
					window.open(embedUrl, '_blank');
					return;
				} else {
					showTabs.set(true);
					showEmbeds.set(true);
					embed.set({
						url: embedUrl,
						title: citation.source?.name || 'Embedded Content',
						source: citation,
						chatId: chatId,
						messageId: id,
						sourceId: sourceId
					});
				}
			} else {
				selectedCitation = citation;
				showCitationModal = true;
			}
		} else {
			selectedCitation = citation;
			showCitationModal = true;
		}
	};

	// Passages read rather than searched for have no distance
	const getDistances = (sources: any[]): number[] =>
		sources
			.flatMap((citation) => citation.distances ?? [])
			.filter((distance) => typeof distance === 'number');

	function calculateShowRelevance(sources: any[]) {
		const distances = getDistances(sources);
		const inRange = distances.filter((d) => d >= -1 && d <= 1).length;
		const outOfRange = distances.length - inRange;

		if (distances.length === 0) {
			return false;
		}

		// A single distance cannot be an outlier
		if (distances.length === 1) {
			return true;
		}

		if (
			(inRange === distances.length - 1 && outOfRange === 1) ||
			(outOfRange === distances.length - 1 && inRange === 1)
		) {
			return false;
		}

		return true;
	}

	function shouldShowPercentage(sources: any[]) {
		return getDistances(sources).every((d) => d >= -1 && d <= 1);
	}

	$: {
		// Attach links without changing how the shared helper groups and numbers passages.
		citations = getCitations(sources).map((citation) => {
			const url = getCitationUrl(citation);
			return url && url !== citation.source?.url
				? { ...citation, source: { ...citation.source, url } }
				: citation;
		});
		console.log('citations', citations);

		showRelevance = calculateShowRelevance(citations);
		showPercentage = shouldShowPercentage(citations);
	}
</script>

<CitationModal
	bind:show={showCitationModal}
	citation={selectedCitation}
	{showPercentage}
	{showRelevance}
/>

{#if citations.length > 0}
	{@const urlCitations = citations.filter((c) => c?.source?.name?.startsWith('http'))}
	<div class=" py-1 -mx-0.5 w-full flex gap-1 items-center flex-wrap">
		<button
			class="text-xs font-normal text-base-600 dark:text-base-300 px-3.5 h-8 rounded-full hover:bg-base-100 dark:hover:bg-base-800 transition flex items-center gap-1 border border-base-100/30 dark:border-base-850/30"
			aria-label={citations.length === 1
				? $i18n.t('Toggle 1 source')
				: $i18n.t('Toggle {{COUNT}} sources', { COUNT: citations.length })}
			aria-expanded={showCitations}
			on:click={() => {
				showCitations = !showCitations;
			}}
		>
			{#if urlCitations.length > 0}
				<div class="flex -space-x-1 items-center">
					{#each urlCitations.slice(0, 3) as citation, idx}
						<img
							src="https://www.google.com/s2/favicons?sz=32&domain={citation.source.name}"
							alt="favicon"
							class="size-4 rounded-full shrink-0 border border-base-0 dark:border-base-850 bg-base-0 dark:bg-base-900"
							on:error={(e) => {
								// LICENSE covers this Open WebUI fallback logo.
								// Do not alter, remove, obscure, or replace it except as LICENSE permits:
								// https://docs.openwebui.com/license.
								if (!e.target.src.endsWith('/favicon.png')) e.target.src = '/favicon.png';
							}}
						/>
					{/each}
					{#if citations.length > 3}
						<div
							class="size-4 rounded-full shrink-0 border border-base-0 dark:border-base-850 bg-base-100 dark:bg-base-800 flex items-center justify-center text-[0.5rem] font-normal text-base-500 dark:text-base-400 whitespace-nowrap tracking-tighter"
							aria-hidden="true"
						>
							+{citations.length - Math.min(urlCitations.length, 3)}
						</div>
					{/if}
				</div>
			{/if}
			<div>
				{#if citations.length === 1}
					{$i18n.t('1 Source')}
				{:else}
					{$i18n.t('{{COUNT}} Sources', {
						COUNT: citations.length
					})}
				{/if}
			</div>
		</button>
		{#if citations.length === 1 && citations[0].source?.url && isValidHttpUrl(citations[0].source.url)}
			<a
				class="inline-flex h-8 items-center rounded-full border border-base-50 px-3.5 text-xs text-base-600 transition hover:bg-base-100 dark:border-base-850/30 dark:text-base-300 dark:hover:bg-base-800"
				href={citations[0].source.url}
				target="_blank"
				rel="noopener noreferrer"
			>
				{$i18n.t('Open source')}
			</a>
		{/if}
	</div>
{/if}

{#if showCitations}
	<div class="py-1.5">
		<div class="text-xs gap-2 flex flex-col">
			{#each citations as citation (citation.id)}
				<div class="flex min-w-0 items-center gap-2">
					<button
						id={`source-${id}-${citation.number}`}
						type="button"
						aria-label={$i18n.t('View source: {{name}}', { name: citationLabel(citation) })}
						class="no-toggle outline-hidden flex min-w-0 flex-1 dark:text-base-300 bg-transparent text-base-600 rounded-xl gap-1.5 items-center"
						on:click={() => openCitation(citation, citation.number)}
					>
						<div class="font-normal bg-base-50 dark:bg-base-850 rounded-md px-1">
							{citation.number}
						</div>
						<div
							class="flex-1 truncate hover:text-base-1000 dark:text-base-0/60 dark:hover:text-base-0 transition text-start"
						>
							{decodeString(citation.source?.name ?? citation.title)}
						</div>
					</button>
					{#if citations.length > 1 && citation.source?.url && isValidHttpUrl(citation.source.url)}
						<a
							class="shrink-0 rounded-full px-2 py-1 text-base-500 transition hover:bg-base-100 hover:text-base-800 dark:text-base-400 dark:hover:bg-base-800 dark:hover:text-base-200"
							href={citation.source.url}
							target="_blank"
							rel="noopener noreferrer"
							aria-label={`${$i18n.t('Open source')}: ${citationLabel(citation)}`}
						>
							{$i18n.t('Open source')}
						</a>
					{/if}
				</div>
			{/each}
		</div>
	</div>
{/if}
