<script lang="ts">
	import { onDestroy, tick } from 'svelte';
	import {
		answerWiloBlocker,
		answerWiloProposal,
		answerWiloQuestion,
		changeWiloTip,
		excludeWiloCase,
		findWiloTips,
		getKnownWiloTips,
		getWiloActivity,
		judgeWiloWork,
		setWiloRule,
		setWiloTipReader,
		shareWiloBlocker,
		shareWiloTip,
		updateWiloActivity,
		type WiloActivity,
		type WiloActivityUpdate,
		type WiloBlocker,
		type WiloCase,
		type WiloDraft,
		type WiloFollowUp,
		type WiloKnownTip,
		type WiloNumber,
		type WiloQuestion,
		type WiloScore,
		type WiloTarget,
		type WiloTip,
		type WiloWork
	} from '$lib/apis/chats';
	import Modal from '../common/Modal.svelte';
	import SettingsSelect from '../common/SettingsSelect.svelte';
	import WiloNotifications from './WiloNotifications.svelte';

	export let pausePending = false;

	const limit = 10;
	const results = {
		posted: 'Pembaruan ditampilkan di chat.',
		quiet: 'Tidak ada perubahan yang perlu ditampilkan.',
		unavailable: 'Pemeriksaan tidak dapat diselesaikan.',
		partial: 'Pemeriksaan selesai dengan cakupan terbatas.'
	};
	const dateTime = new Intl.DateTimeFormat('id-ID', {
		timeZone: 'Asia/Jakarta',
		day: 'numeric',
		month: 'short',
		year: 'numeric',
		hour: '2-digit',
		minute: '2-digit',
		hourCycle: 'h23'
	});
	const day = new Intl.DateTimeFormat('id-ID', {
		timeZone: 'Asia/Jakarta',
		day: 'numeric',
		month: 'short',
		year: 'numeric'
	});
	const states = {
		on_time: 'Tepat waktu, batasnya',
		late: 'Lewat batas',
		unknown: 'Belum pasti, V3 belum dicek setelah batasnya'
	};
	const dueDay = (due: string) => day.format(new Date(`${due}T12:00:00+07:00`));
	const excluded = (item: Pick<WiloCase, 'excluded_by' | 'why'>) =>
		`tidak dihitung, kata ${item.excluded_by}: ${item.why}`;
	const caseNote = (item: WiloCase) =>
		item.excluded_by
			? `${item.person}, ${item.done ? 'selesai' : 'belum selesai'}, ${excluded(item)}`
			: `${item.person}, ${item.done ? 'selesai lewat batas' : 'lewat batas sejak'} ${dueDay(item.due)}`;
	const promise = ({ due_days, goal, period }: Pick<WiloTarget, 'due_days' | 'goal' | 'period'>) =>
		`selesai ${due_days ? `dalam ${due_days} hari kerja` : 'di hari yang sama'}, minimal ${goal}% tepat waktu per ${period === 'month' ? 'bulan' : 'minggu'}`;
	// Rounded down, so 94.6% never looks like a goal of 95%.
	const percent = ({ on_time, late }: WiloScore) =>
		on_time + late ? `${Math.floor((100 * on_time) / (on_time + late))}%` : '';
	const tally = (score: WiloScore) =>
		[
			percent(score) &&
				`${score.on_time} dari ${score.on_time + score.late} tepat waktu (${percent(score)})`,
			score.unknown && `${score.unknown} belum pasti`,
			score.excluded && `${score.excluded} tidak dihitung`
		]
			.filter(Boolean)
			.join(', ') || 'belum ada yang jatuh tempo';
	const blockerState = (row: WiloBlocker) =>
		({
			shared: row.late
				? `Lebih dari satu hari kerja belum dijawab ${row.waits_for}`
				: `Menunggu jawaban ${row.waits_for}`,
			confirmed: `Sedang diurus ${row.answered_by ?? 'pimpinan'}`,
			rejected: row.asked
				? `${row.answered_by ?? 'Kepala divisinya'} tidak bisa membantu: ${row.why}`
				: `Bukan hambatan menurut ${row.answered_by ?? 'pimpinan'}: ${row.why}`,
			resolved: 'Selesai'
		})[row.status];
	const actionStates = {
		done: 'selesai',
		refused: 'tidak jadi, tidak ada yang berubah di V3',
		unknown: 'belum pasti, cek dulu di V3 sebelum mencoba lagi'
	};
	const inputClass =
		'min-w-0 flex-1 rounded-lg border border-base-300 bg-transparent px-2 py-1.5 focus-visible:outline-2 dark:border-base-700';
	const buttonClass =
		'cursor-pointer rounded-lg px-2 py-1.5 text-xs font-medium hover:bg-base-100 dark:hover:bg-base-800 focus-visible:outline-2 focus-visible:-outline-offset-2 disabled:cursor-not-allowed disabled:opacity-50';

	let show = false;
	let activity: WiloActivity | null = null;
	let openItems: WiloFollowUp[] = [];
	let doneItems: WiloFollowUp[] = [];
	let text = '';
	let loadError = '';
	let saveError = '';
	let saving = false;
	let destroyed = false;
	let listed = false;
	let writing = ''; // What the open form is about: a request, a blocker, a draft or a tip.
	let reason = '';
	let division = ''; // Which one is asked for help.
	let words = '';
	let dailyMax = 5; // For an action without asking,
	let days = 30; // and how long that lasts.
	let known: WiloKnownTip[] | null = null; // Tips that may already solve it. Null until they were looked up.
	let opened: WiloTip | null = null; // The tip as it was when its form was opened.
	let query = '';
	let formError = ''; // What to change in the open form.
	let notice = '';
	let opener: HTMLElement | undefined; // The button that opened the form.
	let title: HTMLElement;
	let token = '';
	let read: AbortController | null = null;
	let poll: ReturnType<typeof setInterval> | undefined;

	$: listed = !!activity?.requests?.listed;
	$: unread = listed && activity?.requests?.since === null; // V3 shows them no requests, only other work.
	$: openItems = activity?.items.filter((item) => !item.done) ?? [];
	$: doneItems = activity?.items.filter((item) => item.done) ?? [];
	$: blockers = activity?.blockers ?? null;
	$: asked = blockers?.divisions.find((row) => row.id === division);
	$: tips = activity?.tips ?? null;
	$: blocked = new Set(blockers?.rows.filter((row) => row.mine && row.open).map((row) => row.item_id));
	$: trimmed = text.trim();
	$: tooLong = /^.{201}/su.test(trimmed);

	const lostAccess = (error: unknown) =>
		error instanceof Error && (error.cause === 401 || error.cause === 403 || error.cause === 404);

	async function refresh() {
		if (!show || saving || read || document.hidden) return;
		if (token !== localStorage.token) return close();
		const request = (read = new AbortController());
		try {
			// The team part covers everyone and changes with the check of V3, so read it only when the dialog opens.
			const latest = await getWiloActivity(
				token,
				AbortSignal.any([request.signal, AbortSignal.timeout(10000)]),
				!activity?.teams
			);
			if (!request.signal.aborted) {
				const { teams, numbers, blockers, tips, push, actions, rules, questions } = activity ?? {};
				activity = { teams, numbers, blockers, tips, push, actions, rules, questions, ...latest };
				loadError = '';
			}
		} catch (error) {
			if (!request.signal.aborted) {
				if (lostAccess(error)) activity = null;
				loadError = 'Aktivitas belum bisa dimuat.';
			}
		} finally {
			if (read === request) read = null;
		}
	}

	function cancelRead() {
		read?.abort();
		read = null;
	}

	function open() {
		if (show || pausePending) return;
		if (token !== localStorage.token) {
			if (saving) return;
			token = localStorage.token;
			text = writing = reason = words = '';
		}
		if (!saving) activity = null;
		loadError = saveError = formError = notice = query = '';
		show = true;
		void refresh();
		poll = setInterval(refresh, 5000);
	}

	function close() {
		show = false;
		clearInterval(poll);
		cancelRead();
	}

	async function save(update: WiloActivityUpdate) {
		if (!activity || !show || saving) return;
		if (token !== localStorage.token) return close();
		cancelRead();
		saving = true;
		saveError = '';
		try {
			const latest = await updateWiloActivity(token, update, AbortSignal.timeout(10000));
			if (destroyed) return;
			activity = { ...activity, ...latest };
			loadError = '';
			if ('text' in update) text = '';
		} catch (error) {
			if (destroyed) return;
			if (lostAccess(error)) activity = null;
			saveError = 'Perubahan belum bisa dipastikan. Periksa aktivitas sebelum mencoba lagi.';
		} finally {
			saving = false;
			if (!destroyed && saveError) void refresh();
		}
	}

	function write(id: string, from?: HTMLElement, start = '', why = '') {
		opener = from ?? opener;
		writing = writing === id ? '' : id;
		words = start;
		reason = why;
		formError = '';
		known = null;
		if (!writing) void refocus();
	}

	async function refocus() {
		await tick();
		(opener?.isConnected ? opener : title)?.focus({ preventScroll: true });
	}

	// The lists scroll. People have to see who will read it before they send it, and why it was refused.
	function reveal(part: HTMLElement) {
		part.scrollIntoView({ block: 'nearest' });
		part.querySelector<HTMLElement>('select, textarea')?.focus({ preventScroll: true });
	}

	async function send(form: string, request: () => Promise<Partial<WiloActivity>>) {
		if (!activity || !show || saving) return;
		if (token !== localStorage.token) return close();
		cancelRead();
		saving = true;
		saveError = formError = notice = '';
		try {
			const latest = await request();
			if (destroyed) return;
			activity = { ...activity, ...latest };
			if (latest.tips) query = '';
			notice = 'Tersimpan.';
			// A form about something else stays open, with its text.
			if (writing === form) writing = '';
			if (!writing) void refocus();
		} catch (error) {
			if (destroyed) return;
			const cause = error instanceof Error ? error.cause : null;
			if (cause === 400) {
				formError = (error as Error).message;
				return;
			}
			// Someone answered first, the request is closed, or the reply got lost. Read everything again.
			activity = opened = null;
			query = '';
			saveError =
				cause === 409
					? (error as Error).message
					: 'Belum pasti terkirim. Periksa daftarnya sebelum mencoba lagi.';
		} finally {
			saving = false;
			if (!destroyed && !activity) void refresh();
		}
	}

	async function share(id: string, audience: string) {
		if (tips && !known && !saving) {
			// A colleague may have solved this before. Finding nothing, or not being able to look, never stops the blocker.
			saving = true;
			const found = await getKnownWiloTips(token, words).catch(() => []);
			saving = false;
			if (destroyed || writing !== id) return;
			known = found;
			if (found.length) return;
		}
		await send(id, () => shareWiloBlocker(token, { item_id: id, reason, text: words, audience }));
	}
	const askDivision = () => {
		if (asked) void send('division', () => shareWiloBlocker(token, { to_team: asked.id, text: words, audience: asked.audience }));
	};
	const answer = (row: WiloBlocker, answer: 'confirmed' | 'resolved') =>
		send(row.id, () => answerWiloBlocker(token, row.id, { answer }));
	const reject = (row: WiloBlocker) =>
		send(row.id, () => answerWiloBlocker(token, row.id, { answer: 'rejected', why: words }));
	const shareTip = (form: string, about: { draft_id?: string; blocker_id?: string; reason?: string } = {}) => {
		const audience = about.reason ? blockers?.audience : tips?.audience;
		if (audience) void send(form, () => shareWiloTip(token, { text: words, audience, ...about }));
	};
	const openTip = (row: WiloTip, change: 'wrong' | 'edit', from: HTMLElement, start = '') => {
		opened = row;
		write(`${change}-${row.id}`, from, start);
	};
	// The list can be newer than an open form. What counts is the tip they were writing about.
	const changeTip = (row: WiloDraft | WiloTip, change: 'right' | 'wrong' | 'edit' | 'remove', text = '') => {
		const seen = (change === 'wrong' || change === 'edit') && opened ? opened : row;
		const seen_why = 'wrong_why' in seen ? seen.wrong_why : null;
		return send(`${change}-${row.id}`, () => changeWiloTip(token, row.id, { change, seen: seen.text, seen_why, text }));
	};
	const setReader = (id: string, reader: string, reads: boolean) =>
		send('', () => setWiloTipReader(token, id, reader, reads));
	async function findTips() {
		if (saving) return;
		saving = true;
		saveError = '';
		const found = await findWiloTips(token, query).catch(() => null);
		saving = false;
		if (destroyed || !activity) return;
		if (found) activity = { ...activity, tips: found };
		else saveError = 'Tips belum bisa dicari.';
	}
	const judge = (item: WiloWork, verdict: 'right' | 'wrong') =>
		send(item.id, () => judgeWiloWork(token, item.id, verdict, words));
	// Benar disappears after this tap, and Salah next to it stays.
	const agree = (item: WiloWork, button: HTMLElement) => {
		opener = button.nextElementSibling as HTMLElement;
		opener.focus();
		void judge(item, 'right');
	};
	const setRule = (tool: string, max: number | null) => send(tool, () => setWiloRule(token, tool, max, days));
	const answerQuestion = (row: WiloQuestion, answer: string | null) =>
		send(row.id, () => answerWiloQuestion(token, row.id, answer));
	const decide = (row: WiloNumber, answer: 'confirmed' | 'rejected') =>
		send('', () => answerWiloProposal(token, row.id, answer));
	const exclude = (item: WiloCase, why: string | null) =>
		send(`team-${item.id}`, async () => ({ teams: await excludeWiloCase(token, item.id, why) }));

	function add() {
		if (trimmed && !tooLong && openItems.length < limit) void save({ text: trimmed });
	}

	onDestroy(() => {
		destroyed = true;
		close();
	});
</script>

<svelte:document on:visibilitychange={refresh} />

<button
	type="button"
	class="{buttonClass} shrink-0 text-base-700 dark:text-base-200"
	data-testid="wilo-activity-open"
	aria-haspopup="dialog"
	disabled={pausePending}
	on:click|stopPropagation={open}
>
	Aktivitas
</button>

<Modal {show} onRequestClose={close} size="sm" ariaLabel="Aktivitas Wilo">
	<div class="space-y-4 p-4 text-sm text-base-800 dark:text-base-100" lang="id">
		<div class="flex items-center justify-between gap-2">
			<h2 class="text-base font-semibold outline-hidden" tabindex="-1" bind:this={title}>Aktivitas Wilo</h2>
			<button type="button" class={buttonClass} on:click={close}>Tutup</button>
		</div>

		{#if loadError}
			<div class="flex flex-wrap items-center gap-2">
				<p role="status" class="text-base-600 dark:text-base-300">{loadError}</p>
				<button type="button" class={buttonClass} on:click={refresh}>Muat ulang</button>
			</div>
		{:else if !activity}
			<p role="status">Memuat aktivitas…</p>
		{/if}
		{#if saveError}<p role="alert">{saveError}</p>{/if}
		<p role="status" class="sr-only">{notice}</p>

		{#if activity}
			<div class="rounded-xl bg-base-50 p-3 dark:bg-base-850" aria-live="polite">
				<p class="mb-2 font-medium" data-testid="wilo-activity-status">
					{activity.running
						? 'Sedang memeriksa'
						: activity.next_at === null
							? 'Pemeriksaan dijeda'
							: 'Menunggu waktu pemeriksaan'}
				</p>
				<dl class="grid gap-x-3 gap-y-1 text-xs sm:grid-cols-[auto_1fr]">
					<dt class="text-base-600 dark:text-base-300">Pemeriksaan terakhir</dt>
					<dd data-testid="wilo-activity-last">{@render time(activity.last_at, 'Belum pernah')}</dd>
					<dt class="text-base-600 dark:text-base-300">Hasil terakhir</dt>
					<dd data-testid="wilo-activity-result">{activity.result ? results[activity.result] : 'Belum ada hasil'}</dd>
					<dt class="text-base-600 dark:text-base-300">Pemeriksaan berikutnya</dt>
					<dd data-testid="wilo-activity-next">{@render time(activity.next_at, 'Tidak terjadwal')}</dd>
				</dl>
			</div>

			{#if activity.requests}
				<div class="space-y-2" data-testid="wilo-requests">
					<h3 class="font-medium">
						Permintaan di V3{listed && !unread ? ` (${activity.requests.open.length})` : ''}
					</h3>
					<p class="text-xs leading-relaxed text-base-600 dark:text-base-300">
						{#if !activity.requests.signed_in}
							Sambungkan ERP di chat Wilo untuk melihat permintaanmu di V3.
						{:else if !listed && activity.next_at === null}
							Selama ringkasan dijeda, Wilo tidak mengecek V3. Lanjutkan ringkasan untuk mengisi daftar ini lagi.
						{:else if !listed}
							Daftar ini terisi setelah pengecekan berikutnya, Senin–Sabtu pukul 07.00–18.00 WIB. Kalau besok masih kosong, hubungi IT.
						{:else}
							V3 terakhir dicek {@render time(activity.requests.checked_at, '')}.
							{#if activity.requests.since === null}
								Akun V3 kamu tidak punya akses ke daftar permintaan, jadi Wilo tidak bisa menampilkannya.
							{:else}
								Selesai minggu ini: {activity.requests.done_this_week}. Wilo hanya membaca permintaanmu sendiri sejak
								{day.format(activity.requests.since * 1000)}. Yang lebih lama hanya ada di V3.
							{/if}
						{/if}
					</p>
					{#if activity.requests.target && !unread}{@render score(activity.requests.target)}{/if}
					{#if activity.requests.open.length}
						<ul class="max-h-72 space-y-1 overflow-y-auto">
							{#each activity.requests.open as item (item.id)}
								{@render request(item, item.person ? `Dari ${item.person}, masuk` : 'Masuk', item.since, true)}
							{/each}
						</ul>
					{:else if listed && !unread}
						<p class="text-xs text-base-600 dark:text-base-300">Tidak ada yang belum selesai.</p>
					{/if}
					{#if activity.requests.cases.length}
						<details data-testid="wilo-cases">
							<summary class="{buttonClass} w-fit">
								Permintaan di balik skor ini ({activity.requests.cases.length})
							</summary>
							<ul class="mt-1 max-h-72 space-y-1 overflow-y-auto">
								{#each activity.requests.cases as item (item.id)}
									{@render request(
										{ ...item, id: `case-${item.id}`, due: null },
										item.state === 'excluded'
											? `Permintaan ini ${excluded(item)}`
											: item.due && item.state !== 'unknown'
												? `${states[item.state]} ${dueDay(item.due)}`
												: states[item.state]
									)}
								{/each}
							</ul>
						</details>
					{/if}
				</div>

				{#if activity.requests.made.length}
					<div class="space-y-2" data-testid="wilo-made">
						<h3 class="font-medium">
							Permintaan yang kamu buat ({activity.requests.made.filter((item) => item.done_at === null).length})
						</h3>
						<p class="text-xs leading-relaxed text-base-600 dark:text-base-300">
							Yang belum selesai di atas, lalu yang selesai dalam 7 hari terakhir.
						</p>
						<ul class="max-h-72 space-y-1 overflow-y-auto">
							{#each activity.requests.made as item (item.id)}
								{#if item.done_at === null}
									{@render request(item, `${item.person ? `Di ${item.person}` : 'Belum ada penerima'}, dibuat`, item.since)}
								{:else}
									{@render request(item, 'Selesai', item.done_at)}
								{/if}
							{/each}
						</ul>
					</div>
				{/if}
			{/if}

			{#each activity.requests?.sources ?? [] as part (part.source)}
				<div class="space-y-2" data-testid="wilo-source">
					<h3 class="font-medium">{part.title} ({part.count})</h3>
					{#if part.testing}
						<p class="text-xs leading-relaxed text-base-600 dark:text-base-300">
							Daftar ini masih diuji, jadi baru kamu dan penguji lain yang melihatnya. Cek di V3, lalu pilih Benar atau Salah.
						</p>
					{/if}
					<ul class="max-h-72 space-y-1 overflow-y-auto">
						{#each part.rows as item (item.id)}{@render work(item, part.testing)}{/each}
					</ul>
					{#if part.count > part.rows.length}
						<p class="text-xs text-base-600 dark:text-base-300">{part.count - part.rows.length} lainnya ada di V3.</p>
					{/if}
				</div>
			{/each}

			{#if blockers?.rows.length || blockers?.divisions.length}
				<div class="space-y-2" data-testid="wilo-blockers">
					<div class="flex flex-wrap items-center justify-between gap-x-2">
						<h3 class="font-medium">Hambatan ({blockers.rows.filter((row) => row.open).length})</h3>
						{#if blockers.divisions.length}
							<button
								type="button"
								class={buttonClass}
								aria-expanded={writing === 'division'}
								data-testid="wilo-division-ask"
								disabled={saving}
								on:click={(event) => write('division', event.currentTarget)}
							>Minta bantuan divisi lain</button>
						{/if}
					</div>
					{#if writing === 'division'}
						<form use:reveal class="w-full space-y-2 pb-1" data-testid="wilo-division-form" on:submit|preventDefault={askDivision}>
							<SettingsSelect ariaLabel="Divisi mana?" aria-describedby="wilo-form-note" bind:value={division} disabled={saving}>
								<option value="" disabled>Divisi mana?</option>
								{#each blockers.divisions as row (row.id)}<option value={row.id}>{row.name}</option>{/each}
							</SettingsSelect>
							<div id="wilo-form-note" class="text-xs leading-relaxed text-base-600 dark:text-base-300">
								{asked?.audience ?? 'Permintaanmu dibaca kepala divisinya, bukan stafnya.'}
							</div>
							{@render sentence('Kamu butuh apa dari mereka?', 'Kirim', !asked)}
						</form>
					{/if}
					<ul class="max-h-96 space-y-1 overflow-y-auto">
						{#each blockers.rows as row (row.id)}{@render blocker(row)}{/each}
					</ul>
				</div>
			{/if}

			{#if activity.questions}
				<div class="space-y-2" data-testid="wilo-questions">
					<h3 class="font-medium">
						Pertanyaan ({activity.questions.filter((row) => row.answered_at === null).length})
					</h3>
					{#if activity.questions.length}
						<ul class="max-h-96 space-y-1 overflow-y-auto">
							{#each activity.questions as row (row.id)}{@render question(row)}{/each}
						</ul>
					{:else}
						<p class="text-xs text-base-600 dark:text-base-300">
							Belum ada. Tulis di chat kalau mau tanya teman, misalnya: tanya Sari, dokumennya sudah dikirim belum?
						</p>
					{/if}
				</div>
			{/if}

			{#if tips?.drafts.length}
				<div class="space-y-2" data-testid="wilo-drafts">
					<h3 class="font-medium">Draf dari obrolanmu ({tips.drafts.length})</h3>
					<p class="text-xs leading-relaxed text-base-600 dark:text-base-300">
						Wilo membaca obrolanmu sendiri untuk menemukan ini. Cuma kamu yang bisa melihatnya sampai kamu bagikan.
						Draf dihapus setelah 30 hari.
					</p>
					<ul class="max-h-72 space-y-1 overflow-y-auto">
						{#each tips.drafts as row (row.id)}{@render draft(row)}{/each}
					</ul>
				</div>
			{/if}

			{#if tips}
				<div class="space-y-2" data-testid="wilo-tips">
					<div class="flex items-center justify-between gap-2">
						<h3 class="font-medium">Tips tim ({tips.total})</h3>
						{#if tips.audience}
							<button
								type="button"
								class={buttonClass}
								aria-expanded={writing === 'tip'}
								data-testid="wilo-tip-write"
								disabled={saving}
								on:click={(event) => write('tip', event.currentTarget)}
							>Tulis tips</button>
						{/if}
					</div>
					{#if !tips.audience}
						<p class="text-xs text-base-600 dark:text-base-300">
							Wilo belum tahu kamu di divisi mana, jadi kamu belum bisa membagikan tips. Hubungi admin.
						</p>
					{:else if writing === 'tip'}{@render tipForm('tip', () => shareTip('tip'))}{/if}
					{#if tips.total > 10}
						<form class="flex items-center gap-2" data-testid="wilo-tip-find" on:submit|preventDefault={findTips}>
							<input
								type="search"
								class={inputClass}
								aria-label="Cari tips"
								placeholder="Cari tips"
								maxlength="100"
								bind:value={query}
								readonly={saving}
							/>
							<button type="submit" class="{buttonClass} shrink-0" disabled={saving}>Cari</button>
						</form>
					{/if}
					{#if tips.tips.length}
						<ul class="max-h-96 space-y-1 overflow-y-auto">
							{#each tips.tips as row (row.id)}{@render tip(row)}{/each}
						</ul>
					{:else}
						<p class="text-xs text-base-600 dark:text-base-300">
							{tips.total
								? 'Tidak ada tips dengan kata itu.'
								: 'Belum ada. Tips berisi cara kerja yang akan membantu temanmu bulan depan juga.'}
						</p>
					{/if}
					{#each tips.open_to as division (division.id)}
						<details data-testid="wilo-tip-readers">
							<summary class="{buttonClass} w-fit">Tim lain yang boleh membaca tips {division.name}</summary>
							<ul class="mt-1 space-y-1 px-2 text-xs">
								{#each division.teams as team (team.id)}
									<li>
										<label class="flex w-fit items-center gap-2">
											<input
												type="checkbox"
												class="accent-blue-500"
												checked={team.reads}
												disabled={saving}
												on:change={(event) => setReader(division.id, team.id, event.currentTarget.checked)}
											/>
											{team.name}
										</label>
									</li>
								{/each}
							</ul>
						</details>
					{/each}
				</div>
			{/if}

			{#if activity.numbers?.length}
				<div class="space-y-2" data-testid="wilo-numbers">
					<h3 class="font-medium">Target angka ({activity.numbers.length})</h3>
					<ul class="max-h-96 space-y-1 overflow-y-auto">
						{#each activity.numbers as row (row.id)}{@render number(row)}{/each}
					</ul>
				</div>
			{/if}

			{#if activity.teams?.length}
				<div class="space-y-2" data-testid="wilo-teams">
					<h3 class="font-medium">Tim yang kamu pimpin</h3>
					{#each activity.teams as team (team.id)}
						<details class="rounded-lg bg-base-50 px-2 py-1 dark:bg-base-850" data-testid="wilo-team">
							<summary class="cursor-pointer py-1">
								{team.name}:
								{team.target ? tally(team.target.now) : 'belum ada target'}
							</summary>
							<div class="space-y-2 pb-1 text-xs leading-relaxed text-base-600 dark:text-base-300">
								{#if team.target}
									{@render score(team.target)}
								{:else}
									<p>Tulis targetnya di chat, misalnya: permintaan V3 selesai dalam 2 hari kerja, minimal 95%.</p>
								{/if}
								{#if team.people.length}
									<ul class="space-y-1">
										{#each team.people as person (person.id)}
											<li>
												<span class="text-base-800 dark:text-base-100">{person.name}</span>:
												{#if person.checked_at === null}
													belum terhubung
												{:else}
													{person.score ? `${tally(person.score)}, ` : ''}{person.open} belum selesai, dicek {@render time(person.checked_at, '')}
												{/if}
											</li>
										{/each}
									</ul>
								{/if}
								{#if team.late.length}
									<p class="font-medium">Lewat batas dan belum selesai ({team.late.length})</p>
									<ul class="max-h-72 space-y-1 overflow-y-auto">
										{#each team.late as item (item.id)}{@render lateCase(item)}{/each}
									</ul>
								{/if}
								{#if team.settled.length}
									<details data-testid="wilo-settled">
										<summary class="{buttonClass} w-fit">
											Selesai lewat batas atau tidak dihitung ({team.settled.length})
										</summary>
										<ul class="mt-1 max-h-72 space-y-1 overflow-y-auto">
											{#each team.settled as item (item.id)}{@render lateCase(item)}{/each}
										</ul>
									</details>
								{/if}
							</div>
						</details>
					{/each}
				</div>
			{/if}

			{#if activity.actions?.length || activity.rules?.rules.length || activity.rules?.offers.length}
				<div class="space-y-2" data-testid="wilo-actions">
					<h3 class="font-medium">Yang dikerjakan di V3 ({activity.actions?.length ?? 0})</h3>
					<ul class="max-h-72 space-y-1 overflow-y-auto">
						{#each activity.actions ?? [] as row (row.id)}
							<li class="rounded-lg bg-base-50 px-2 py-1 text-xs text-base-600 dark:bg-base-850 dark:text-base-300">
								<div class="break-words text-sm text-base-800 dark:text-base-100">{row.title}</div>
								{@render time(row.at, '')},
								<span class={row.status === 'unknown' ? 'text-red-600 dark:text-red-400' : ''}>{actionStates[row.status]}</span>{row.asked ? '' : ', tanpa tanya dulu'}
							</li>
						{/each}
					</ul>
					{#if activity.rules?.rules.length || activity.rules?.offers.length}
						<ul class="space-y-1">
							{#each activity.rules.rules as row (row.tool)}
								<li class="flex flex-wrap items-center justify-between gap-x-2 rounded-lg bg-base-50 px-2 py-1 dark:bg-base-850" data-testid="wilo-rule">
									<div class="min-w-0 flex-1 basis-48 text-xs text-base-600 dark:text-base-300" id="wilo-rule-{row.tool}">
										<div class="text-sm text-base-800 dark:text-base-100">{row.title} jalan tanpa tanya dulu</div>
										Paling banyak {row.daily_max} sehari, hari ini {row.used}, sampai {dueDay(row.until)}
									</div>
									{@render smallButton(`wilo-rule-${row.tool}`, 'Tanya lagi', () => setRule(row.tool, null))}
								</li>
							{/each}
							{#each activity.rules.offers as row (row.tool)}
								<li class="flex flex-wrap items-center justify-between gap-x-2 rounded-lg bg-base-50 px-2 py-1 dark:bg-base-850" data-testid="wilo-rule-offer">
									<div class="min-w-0 flex-1 basis-48 text-xs text-base-600 dark:text-base-300" id="wilo-rule-{row.tool}">
										<div class="text-sm text-base-800 dark:text-base-100">{row.title}</div>
										Sudah {row.times} kali kamu setujui
									</div>
									{@render smallButton(`wilo-rule-${row.tool}`, 'Tidak usah tanya', (event) => write(row.tool, event.currentTarget))}
									{#if writing === row.tool}
										<form use:reveal class="w-full space-y-2 pb-1 pt-2" data-testid="wilo-rule-form" on:submit|preventDefault={() => setRule(row.tool, dailyMax)}>
											<div id="wilo-form-note" class="text-xs leading-relaxed text-base-600 dark:text-base-300">
												Kalau kamu minta di chat Wilo dan menyebut nama atau kodenya, langsung dikerjakan tanpa kartu
												persetujuan. Semuanya muncul di sini dan di ringkasan pagi. Kamu bisa menghentikannya kapan saja.
											</div>
											<div class="flex flex-wrap items-center gap-2">
												<SettingsSelect ariaLabel="Paling banyak sehari" aria-describedby="wilo-form-note" bind:value={dailyMax} disabled={saving}>
													{#each [5, 10, 20] as count (count)}<option value={count}>{count} kali sehari</option>{/each}
												</SettingsSelect>
												<SettingsSelect ariaLabel="Berapa lama" aria-describedby="wilo-form-note" bind:value={days} disabled={saving}>
													{#each [30, 60, 90] as count (count)}<option value={count}>{count} hari</option>{/each}
												</SettingsSelect>
												<button type="submit" class="{buttonClass} shrink-0 border border-base-200 dark:border-base-700" data-testid="wilo-rule-save" disabled={saving}>Simpan</button>
												<button type="button" class="{buttonClass} shrink-0" disabled={saving} on:click={() => write('')}>Batal</button>
											</div>
											{#if formError}<div use:reveal role="alert" class="text-xs">{formError}</div>{/if}
										</form>
									{/if}
								</li>
							{/each}
						</ul>
					{/if}
				</div>
			{/if}

			<div class={activity.requests ? 'border-t border-base-200 pt-3 dark:border-base-800' : ''}>
				<div class="flex items-center justify-between gap-2">
					<h3 class="font-medium">Cek tambahan siang dan sore</h3>
					<button
						type="button"
						role="switch"
						aria-label="Cek tambahan siang dan sore"
						aria-checked={activity.daytime}
						data-testid="wilo-activity-daytime"
						class="{buttonClass} shrink-0 border border-base-200 dark:border-base-700"
						disabled={saving}
						on:click={() => activity && save({ daytime: !activity.daytime })}
					>
						{activity.daytime ? 'Aktif' : 'Nonaktif'}
					</button>
				</div>
				<p class="mt-1 text-xs leading-relaxed text-base-600 dark:text-base-300">
					Jika aktif, Wilo juga memeriksa Gmail dan Google Calendar setiap Senin–Sabtu pukul
					12.00 dan 16.00 WIB. Wilo hanya memberi kabar jika ada perubahan penting.
				</p>
				<p class="mt-1 text-xs leading-relaxed text-base-600 dark:text-base-300">
					Cek ini hanya membaca cuplikan email masuk dan jadwal hari ini dari akun kerja yang terhubung.
					Jeda ringkasan menghentikan semua pemeriksaan terjadwal.
				</p>
			</div>

			{#if activity.push}<WiloNotifications bind:push={activity.push} {token} {buttonClass} />{/if}

			<div class="space-y-3 border-t border-base-200 pt-3 dark:border-base-800">
				<h3 class="font-medium">Tindak lanjut</h3>
				<form on:submit|preventDefault={add}>
					<label class="block text-xs" for="wilo-follow-up-text">Tindak lanjut baru</label>
					<div class="mt-1 flex items-center gap-2">
						<input
							id="wilo-follow-up-text"
							data-testid="wilo-follow-up-text"
							class={inputClass}
							bind:value={text}
							aria-invalid={tooLong}
							readonly={saving}
						/>
						<button
							type="submit"
							data-testid="wilo-follow-up-add"
							class="{buttonClass} border border-base-200 dark:border-base-700"
							disabled={saving || !trimmed || tooLong || openItems.length >= limit}
						>Tambah</button>
					</div>
					{#if tooLong}<p role="status" class="mt-1 text-xs">Tulis paling banyak 200 karakter.</p>{/if}
				</form>
				<p class="text-xs text-base-600 dark:text-base-300">
					Wilo bisa menambahkan saran dari ringkasan. Tandai yang sudah selesai agar tidak diingatkan lagi.
					Wilo menyimpan maksimal 10 tindak lanjut aktif dan 10 terakhir yang selesai.
				</p>
				{#if openItems.length >= limit}
					<p class="text-xs">Selesaikan atau hapus satu tindak lanjut sebelum menambah atau membuka kembali.</p>
				{/if}
				<h4 class="text-xs font-medium">Belum selesai ({openItems.length})</h4>
				{#if openItems.length}
					<ul class="space-y-1" data-testid="wilo-follow-ups-open">
						{#each openItems as item (item.id)}{@render followUp(item)}{/each}
					</ul>
				{:else}
					<p class="text-xs text-base-600 dark:text-base-300">Tidak ada tindak lanjut yang belum selesai.</p>
				{/if}
				<h4 class="text-xs font-medium">Selesai ({doneItems.length})</h4>
				{#if doneItems.length}
					<ul class="space-y-1" data-testid="wilo-follow-ups-done">
						{#each doneItems as item (item.id)}{@render followUp(item)}{/each}
					</ul>
				{:else}
					<p class="text-xs text-base-600 dark:text-base-300">Belum ada tindak lanjut yang selesai.</p>
				{/if}
			</div>
		{/if}
	</div>
</Modal>

{#snippet time(seconds: number | null, fallback: string)}
	{#if seconds === null}
		{fallback}
	{:else}
		{@const date = new Date(seconds * 1000)}
		<time datetime={date.toISOString()}>{dateTime.format(date)} WIB</time>
	{/if}
{/snippet}

{#snippet score(target: WiloTarget)}
	<p class="text-xs leading-relaxed text-base-600 dark:text-base-300" data-testid="wilo-score">
		Target tim {target.team}: {promise(target)}.
		<span class="font-medium text-base-800 dark:text-base-100">
			{target.period === 'month' ? 'Bulan' : 'Minggu'} ini {tally(target.now)}.
		</span>
		{#if target.before && (percent(target.before) || target.before.unknown || target.before.excluded)}
			{target.before.period === 'month' ? 'Bulan' : 'Minggu'} lalu {tally(target.before)}, targetnya {target.before.goal}%.
		{/if}
		{#if target.next?.goal}
			Mulai {dueDay(target.next.starts_on)}, target tim {target.next.team}: {promise(target.next)}.
		{:else if target.next}
			Target ini berhenti mulai {dueDay(target.next.starts_on)}.
		{/if}
		{#if target.helps}Membantu target perusahaan: {target.helps}.{/if}
	</p>
{/snippet}

{#snippet lateCase(item: WiloCase)}
	{@render request({ ...item, id: `team-${item.id}` }, caseNote(item), undefined, false, item)}
{/snippet}

{#snippet request(item: { id: string; title: string; url: string; due: string | null; late?: boolean }, note: string, at?: number, own = false, late?: WiloCase)}
	{@const audience = own && !blocked.has(item.id) ? blockers?.audience : null}
	<li class="flex flex-wrap items-center justify-between gap-x-2 rounded-lg bg-base-50 px-2 py-1 dark:bg-base-850" data-testid="wilo-request">
		<div class="min-w-0 flex-1 basis-48">
			<div class="break-words text-sm text-base-800 dark:text-base-100" id="wilo-request-{item.id}">{item.title}</div>
			<div class="text-xs text-base-600 dark:text-base-300">
				{note}
				{#if at}{@render time(at, '')}{/if}
				{#if at && item.due}
					<div class={item.late ? 'text-red-600 dark:text-red-400' : ''}>
						{item.late ? 'Lewat batas sejak' : 'Batas'} {dueDay(item.due)}
					</div>
				{/if}
			</div>
		</div>
		<div class="flex flex-wrap items-center">
			{#if audience}
				<button
					type="button"
					class={buttonClass}
					aria-describedby="wilo-request-{item.id}"
					aria-expanded={writing === item.id}
					data-testid="wilo-blocker-write"
					disabled={saving}
					on:click={(event) => write(item.id, event.currentTarget)}
				>Ada kendala</button>
			{/if}
			{#if late?.may_exclude}
				<button
					type="button"
					class={buttonClass}
					aria-describedby="wilo-request-{item.id}"
					aria-expanded={late.excluded_by ? undefined : writing === item.id}
					data-testid="wilo-case-exclude"
					disabled={saving}
					on:click={(event) => (late.excluded_by ? exclude(late, null) : write(item.id, event.currentTarget))}
				>{late.excluded_by ? 'Hitung lagi' : 'Jangan hitung'}</button>
			{/if}
			<a
				class="{buttonClass} shrink-0"
				href={item.url}
				target="_blank"
				rel="noopener noreferrer"
				aria-describedby="wilo-request-{item.id}"
			>Buka di V3</a>
		</div>
		{#if audience && blockers && writing === item.id}
			<form use:reveal class="w-full space-y-2 pb-1 pt-2" data-testid="wilo-blocker-form" on:submit|preventDefault={() => share(item.id, audience)}>
				<SettingsSelect ariaLabel="Kenapa macet?" aria-describedby="wilo-form-note" bind:value={reason} disabled={saving}>
					<option value="" disabled>Kenapa macet?</option>
					{#each Object.entries(blockers.reasons) as [value, label] (value)}<option {value}>{label}</option>{/each}
				</SettingsSelect>
				<div id="wilo-form-note" class="text-xs leading-relaxed text-base-600 dark:text-base-300">
					{audience} Judul permintaan ini ikut terlihat.
				</div>
				{@render sentence('Apa yang macet, dan kamu butuh apa?', known?.length ? 'Tetap bagikan' : 'Bagikan', !reason)}
				{#if known?.length}
					<div use:reveal class="space-y-1 text-xs leading-relaxed" role="status" data-testid="wilo-known-tips">
						<div class="font-medium">Belum terkirim. Mungkin ini solusinya, kalau tidak, tetap bagikan:</div>
						{#each known as row (row.id)}
							<div class="break-words">
								{row.text} <span class="text-base-600 dark:text-base-300">({row.author}, {dueDay(row.date)})</span>
							</div>
						{/each}
					</div>
				{/if}
			</form>
		{:else if late?.may_exclude && !late.excluded_by && writing === item.id}
			<form use:reveal class="w-full space-y-2 pb-1 pt-2" data-testid="wilo-case-form" on:submit|preventDefault={() => exclude(late, words)}>
				<div id="wilo-form-note" class="text-xs leading-relaxed text-base-600 dark:text-base-300">
					Permintaan ini keluar dari skor. {late.person} dan pimpinan tim ini bisa membaca alasannya.
				</div>
				{@render sentence('Kenapa tidak dihitung?', 'Simpan')}
			</form>
		{/if}
	</li>
{/snippet}

{#snippet sentence(label: string, action: string, incomplete = false)}
	<textarea
		class="{inputClass} block w-full resize-none text-sm"
		rows="2"
		aria-label={label}
		aria-describedby="wilo-form-note"
		aria-invalid={!!formError}
		placeholder={label}
		maxlength="300"
		data-testid="wilo-blocker-text"
		bind:value={words}
		readonly={saving}
	></textarea>
	<div class="flex items-center gap-2">
		<button
			type="submit"
			class="{buttonClass} shrink-0 border border-base-200 dark:border-base-700"
			aria-describedby="wilo-form-note"
			data-testid="wilo-blocker-send"
			disabled={saving || incomplete || !words.trim()}
		>{action}</button>
		<button type="button" class="{buttonClass} shrink-0" disabled={saving} on:click={() => write('')}>Batal</button>
	</div>
	{#if formError}<div use:reveal role="alert" class="text-xs">{formError}</div>{/if}
{/snippet}

{#snippet work(item: WiloWork, testing: boolean)}
	<li class="flex flex-wrap items-center justify-between gap-x-2 rounded-lg bg-base-50 px-2 py-1 dark:bg-base-850" data-testid="wilo-work">
		<div class="min-w-0 flex-1 basis-48 break-words" id="wilo-work-{item.id}">
			<div class="text-sm text-base-800 dark:text-base-100">{item.title}</div>
			<div class="text-xs text-base-600 dark:text-base-300">{item.note}{item.verdict === 'right' ? ', kamu bilang benar' : ''}</div>
		</div>
		<div class="flex flex-wrap items-center">
			{#if testing && item.verdict !== 'right'}
				{@render smallButton(`wilo-work-${item.id}`, 'Benar', (event) => agree(item, event.currentTarget))}
			{/if}
			{@render smallButton(`wilo-work-${item.id}`, 'Salah', (event) => write(item.id, event.currentTarget))}
			<a
				class="{buttonClass} shrink-0"
				href={item.url}
				target="_blank"
				rel="noopener noreferrer"
				aria-describedby="wilo-work-{item.id}"
			>Buka di V3</a>
		</div>
		{#if writing === item.id}
			<form use:reveal class="w-full space-y-2 pb-1 pt-2" data-testid="wilo-work-wrong" on:submit|preventDefault={() => judge(item, 'wrong')}>
				<div id="wilo-form-note" class="text-xs leading-relaxed text-base-600 dark:text-base-300">
					Admin membaca alasanmu untuk memperbaiki daftar ini. Baris ini hilang dari daftarmu.
				</div>
				{@render sentence('Apa yang salah?', 'Kirim')}
			</form>
		{/if}
	</li>
{/snippet}

{#snippet number(row: WiloNumber)}
	<li class="flex flex-wrap items-center justify-between gap-x-2 rounded-lg bg-base-50 px-2 py-1 dark:bg-base-850" data-testid="wilo-number">
		<div class="min-w-0 flex-1 basis-48 break-words text-xs leading-relaxed text-base-600 dark:text-base-300" id="wilo-number-{row.id}">
			<div class="text-sm text-base-800 dark:text-base-100">{row.name}, {row.company ? 'target perusahaan' : row.team}</div>
			<div>
				<span class="font-medium text-base-800 dark:text-base-100">{row.now ?? 'Belum terbaca'}</span>, target {row.goal}{row.reached === null ? '' : row.reached ? ', tercapai' : ', belum tercapai'}
			</div>
			{#if row.before}<div>Sebelumnya {row.before}</div>{/if}
			{#if row.starts_on}<div>Mulai {dueDay(row.starts_on)}</div>{/if}
			{#if row.ends_on}<div>Sampai {dueDay(row.ends_on)}</div>{/if}
			{#if row.helps}<div>Membantu target perusahaan: {row.helps}</div>{/if}
			{#each row.helped_by as helper}<div>Dibantu {helper}</div>{/each}
			<div>
				Dari {#if row.url}<a class="underline" href={row.url} target="_blank" rel="noopener noreferrer">{row.from}</a>{:else}{row.from}{/if},
				dibaca dengan akses {row.set_by}{#if row.read_at}, {@render time(row.read_at, '')}{/if}
			</div>
			{#if row.partial}<div>Hanya pelanggan yang ditugaskan ke {row.set_by} di V3</div>{/if}
			{#if row.problem}<div class="text-red-600 dark:text-red-400">{row.problem}</div>{/if}
			{#if row.waiting}<div>Usulan {row.set_by}, menunggu persetujuan pimpinan perusahaan</div>{/if}
		</div>
		{#if row.waiting}
			<div class="flex flex-wrap items-center">
				{#if row.may_confirm}{@render smallButton(`wilo-number-${row.id}`, 'Setujui', () => decide(row, 'confirmed'))}{/if}
				{@render smallButton(`wilo-number-${row.id}`, row.may_confirm ? 'Tolak' : 'Batalkan', () => decide(row, 'rejected'))}
			</div>
		{/if}
	</li>
{/snippet}

{#snippet blocker(row: WiloBlocker)}
	<li class="flex flex-wrap items-center justify-between gap-x-2 rounded-lg bg-base-50 px-2 py-1 dark:bg-base-850" data-testid="wilo-blocker">
		<div class="min-w-0 flex-1 basis-48 text-xs text-base-600 dark:text-base-300" id="wilo-blocker-{row.id}">
			<div class="break-words text-sm text-base-800 dark:text-base-100">{row.reason}: {row.text}</div>
			{#if row.title}
				<div class="break-words">
					Permintaan <a class="underline" href={row.url} target="_blank" rel="noopener noreferrer">{row.title}</a>
				</div>
			{/if}
			<div>{row.mine ? 'Dari kamu' : `Dari ${row.author}`}, {@render time(row.shared_at, '')}</div>
			<div class="break-words {row.late ? 'text-red-600 dark:text-red-400' : ''}">{blockerState(row)}</div>
		</div>
		<div class="flex flex-wrap items-center">
			{#if row.may_answer && row.status === 'shared'}
				{@render reply(row, 'Saya urus', () => answer(row, 'confirmed'))}
			{/if}
			{#if row.open && (row.may_answer || row.mine)}
				{@render reply(row, row.mine ? 'Sudah beres' : 'Selesai', () => answer(row, 'resolved'))}
			{/if}
			{#if row.may_answer && row.status === 'shared'}
				{@render reply(row, row.asked ? 'Tidak bisa' : 'Bukan hambatan', (event) => write(row.id, event.currentTarget))}
			{/if}
			{#if tips?.audience && tips.solved.includes(row.id)}
				{@render reply(row, 'Bagikan solusinya', (event) => write(row.id, event.currentTarget))}
			{/if}
		</div>
		{#if tips?.audience && tips.solved.includes(row.id) && writing === row.id}
			{@render tipForm('Bagaimana akhirnya beres?', () => shareTip(row.id, { blocker_id: row.id }))}
		{/if}
		{#if row.may_answer && row.status === 'shared' && writing === row.id}
			<form use:reveal class="w-full space-y-2 pb-1 pt-2" data-testid="wilo-blocker-reject" on:submit|preventDefault={() => reject(row)}>
				<div id="wilo-form-note" class="text-xs leading-relaxed text-base-600 dark:text-base-300">
					{row.author}, {row.asked ? 'pimpinan perusahaan' : 'pimpinan di atasnya'} dan semua kepala divisi bisa membaca alasan ini.
				</div>
				{@render sentence(row.asked ? 'Kenapa tidak bisa?' : 'Kenapa ini bukan hambatan?', 'Kirim')}
			</form>
		{/if}
	</li>
{/snippet}

{#snippet question(row: WiloQuestion)}
	<li class="flex flex-wrap items-center justify-between gap-x-2 rounded-lg bg-base-50 px-2 py-1 dark:bg-base-850" data-testid="wilo-question">
		<div class="min-w-0 flex-1 basis-48 text-xs text-base-600 dark:text-base-300" id="wilo-question-{row.id}">
			<div class="break-words text-sm text-base-800 dark:text-base-100">{row.text}</div>
			<div>{row.mine ? 'Ke' : 'Dari'} {row.person}, {@render time(row.asked_at, '')}</div>
			{#if row.answered_at !== null}
				<div class="break-words text-base-800 dark:text-base-100">
					{row.mine ? `Jawaban ${row.person}` : 'Jawabanmu'}: {row.answer}
				</div>
			{:else if row.mine}
				<div>Belum dijawab</div>
			{/if}
		</div>
		{#if row.answered_at === null}
			<div class="flex flex-wrap items-center">
				{#if row.mine}
					{@render smallButton(`wilo-question-${row.id}`, 'Batalkan', () => answerQuestion(row, null))}
				{:else}
					{@render smallButton(`wilo-question-${row.id}`, 'Jawab', (event) => write(row.id, event.currentTarget))}
				{/if}
			</div>
			{#if !row.mine && writing === row.id}
				<form use:reveal class="w-full space-y-2 pb-1 pt-2" data-testid="wilo-question-form" on:submit|preventDefault={() => answerQuestion(row, words)}>
					<div id="wilo-form-note" class="text-xs leading-relaxed text-base-600 dark:text-base-300">
						Hanya {row.person} yang membaca jawabanmu.
					</div>
					{@render sentence('Jawabanmu', 'Kirim')}
				</form>
			{/if}
		{/if}
	</li>
{/snippet}

{#snippet tipForm(label: string, act: () => void)}
	<form use:reveal class="w-full space-y-2 pb-1 pt-2" data-testid="wilo-tip-form" on:submit|preventDefault={act}>
		<div id="wilo-form-note" class="text-xs leading-relaxed text-base-600 dark:text-base-300">{tips?.audience}</div>
		{@render sentence(label === 'tip' ? 'Apa yang perlu temanmu tahu?' : label, 'Bagikan')}
	</form>
{/snippet}

{#snippet draft(row: WiloDraft)}
	{@const audience = row.reason ? blockers?.audience : tips?.audience}
	<li class="flex flex-wrap items-center justify-between gap-x-2 rounded-lg bg-base-50 px-2 py-1 dark:bg-base-850" data-testid="wilo-draft">
		<div class="min-w-0 flex-1 basis-48 text-xs text-base-600 dark:text-base-300" id="wilo-draft-{row.id}">
			<div class="break-words text-sm text-base-800 dark:text-base-100">{row.text}</div>
			{row.reason ? `Hambatan: ${blockers?.reasons[row.reason] ?? 'Lainnya'}` : 'Tips untuk tim'}, {@render time(row.created_at, '')}
		</div>
		<div class="flex flex-wrap items-center">
			{#if audience}
				{@render smallButton(`wilo-draft-${row.id}`, 'Bagikan', (event) => write(row.id, event.currentTarget, row.text, row.reason ?? ''))}
			{/if}
			{@render smallButton(`wilo-draft-${row.id}`, 'Hapus', () => changeTip(row, 'remove'))}
		</div>
		{#if audience && writing === row.id}
			<form
				use:reveal
				class="w-full space-y-2 pb-1 pt-2"
				data-testid="wilo-draft-form"
				on:submit|preventDefault={() => shareTip(row.id, { draft_id: row.id, ...(row.reason && { reason }) })}
			>
				{#if row.reason && blockers}
					<SettingsSelect ariaLabel="Kenapa macet?" aria-describedby="wilo-form-note" bind:value={reason} disabled={saving}>
						{#each Object.entries(blockers.reasons) as [value, label] (value)}<option {value}>{label}</option>{/each}
					</SettingsSelect>
				{/if}
				<div id="wilo-form-note" class="text-xs leading-relaxed text-base-600 dark:text-base-300">{audience}</div>
				{@render sentence('Isi yang dibagikan', 'Bagikan')}
			</form>
		{/if}
	</li>
{/snippet}

{#snippet tip(row: WiloTip)}
	<li class="flex flex-wrap items-center justify-between gap-x-2 rounded-lg bg-base-50 px-2 py-1 dark:bg-base-850" data-testid="wilo-tip">
		<div class="min-w-0 flex-1 basis-48 text-xs text-base-600 dark:text-base-300" id="wilo-tip-{row.id}">
			<div class="break-words text-sm text-base-800 dark:text-base-100">{row.text}</div>
			<div>{row.mine ? 'Dari kamu' : `Dari ${row.author}`}, {row.team}, {day.format(row.shared_at * 1000)}{row.checked_by ? `, dicek ${row.checked_by}` : ''}</div>
			{#if row.wrong_by}
				<div class="break-words text-red-600 dark:text-red-400">
					Salah menurut {row.wrong_by}: {row.wrong_why}. Wilo tidak memakainya sampai diperbaiki.
				</div>
			{/if}
		</div>
		<div class="flex flex-wrap items-center">
			{#if row.may_check && !row.checked_by}{@render smallButton(`wilo-tip-${row.id}`, 'Benar', () => changeTip(row, 'right'))}{/if}
			{#if !row.wrong_by}
				{@render smallButton(`wilo-tip-${row.id}`, 'Salah', (event) => openTip(row, 'wrong', event.currentTarget))}
			{/if}
			{#if row.may_change}
				{@render smallButton(`wilo-tip-${row.id}`, 'Ubah', (event) => openTip(row, 'edit', event.currentTarget, row.text))}
				{@render smallButton(`wilo-tip-${row.id}`, 'Hapus', () => changeTip(row, 'remove'))}
			{/if}
		</div>
		{#if writing === `wrong-${row.id}` && !row.wrong_by}
			<form use:reveal class="w-full space-y-2 pb-1 pt-2" data-testid="wilo-tip-wrong" on:submit|preventDefault={() => changeTip(row, 'wrong', words)}>
				<div id="wilo-form-note" class="text-xs leading-relaxed text-base-600 dark:text-base-300">
					Semua yang bisa membaca tips ini melihat alasanmu. Penulis dan supervisornya diberi tahu.
				</div>
				{@render sentence('Apa yang salah?', 'Kirim')}
			</form>
		{:else if writing === `edit-${row.id}` && row.may_change}
			<form use:reveal class="w-full space-y-2 pb-1 pt-2" data-testid="wilo-tip-edit" on:submit|preventDefault={() => changeTip(row, 'edit', words)}>
				<div id="wilo-form-note" class="text-xs leading-relaxed text-base-600 dark:text-base-300">
					{row.mine ? 'Yang membacanya tetap sama.' : 'Tips ini akan tampil atas namamu.'}
				</div>
				{@render sentence('Isi tips', 'Simpan')}
			</form>
		{/if}
	</li>
{/snippet}

{#snippet smallButton(about: string, label: string, act: (event: MouseEvent & { currentTarget: HTMLElement }) => void)}
	<button type="button" class={buttonClass} aria-describedby={about} disabled={saving} on:click={act}>{label}</button>
{/snippet}

{#snippet reply(row: WiloBlocker, label: string, act: (event: MouseEvent & { currentTarget: HTMLElement }) => void)}
	<button
		type="button"
		class={buttonClass}
		aria-describedby="wilo-blocker-{row.id}"
		data-testid="wilo-blocker-reply"
		disabled={saving}
		on:click={act}
	>{label}</button>
{/snippet}

{#snippet followUp(item: WiloFollowUp)}
	<li class="flex flex-wrap items-center justify-between gap-x-2 rounded-lg bg-base-50 px-2 py-1 dark:bg-base-850" data-testid="wilo-follow-up">
		<p class="min-w-0 flex-1 break-words" id="wilo-follow-up-{item.id}">{item.text}</p>
		<div class="flex flex-wrap items-center">
			<button
				type="button"
				class={buttonClass}
				aria-describedby="wilo-follow-up-{item.id}"
				data-testid={item.done ? 'wilo-follow-up-reopen' : 'wilo-follow-up-complete'}
				disabled={saving || (item.done && openItems.length >= limit)}
				on:click={() => save({ id: item.id, done: !item.done })}
			>{item.done ? 'Buka kembali' : 'Tandai selesai'}</button>
			<button
				type="button"
				class={buttonClass}
				aria-describedby="wilo-follow-up-{item.id}"
				data-testid="wilo-follow-up-remove"
				disabled={saving}
				on:click={() => save({ remove: item.id })}
			>Hapus</button>
		</div>
	</li>
{/snippet}
