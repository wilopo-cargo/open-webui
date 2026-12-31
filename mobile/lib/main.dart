import 'package:flutter/material.dart';

import 'src/api_client.dart';
import 'src/models.dart';
import 'src/token_store.dart';

void main() {
  WidgetsFlutterBinding.ensureInitialized();
  runApp(const WiloApp());
}

class WiloApp extends StatefulWidget {
  const WiloApp({super.key});

  @override
  State<WiloApp> createState() => _WiloAppState();
}

class _WiloAppState extends State<WiloApp> {
  final _tokenStore = TokenStore();
  final _api = ApiClient();
  String? _token;
  bool _loading = true;

  @override
  void initState() {
    super.initState();
    _restoreToken();
  }

  Future<void> _restoreToken() async {
    final token = await _tokenStore.read();
    if (!mounted) return;
    setState(() {
      _token = token;
      _loading = false;
    });
  }

  Future<void> _signedIn(String token) async {
    await _tokenStore.write(token);
    if (!mounted) return;
    setState(() => _token = token);
  }

  Future<void> _signOut() async {
    await _tokenStore.clear();
    if (!mounted) return;
    setState(() => _token = null);
  }

  @override
  Widget build(BuildContext context) {
    final colorScheme = ColorScheme.fromSeed(
      seedColor: const Color(0xFF9CA3AF),
      brightness: Brightness.dark,
    ).copyWith(
      surface: const Color(0xFF0D0D0D),
      surfaceContainer: const Color(0xFF171717),
      surfaceContainerHighest: const Color(0xFF262626),
      primary: const Color(0xFFF5F5F5),
      onPrimary: const Color(0xFF111111),
      secondary: const Color(0xFFBDBDBD),
      onSurface: const Color(0xFFF5F5F5),
      outline: const Color(0xFF505050),
    );

    return MaterialApp(
      debugShowCheckedModeBanner: false,
      title: 'Wilo',
      theme: ThemeData(
        useMaterial3: true,
        brightness: Brightness.dark,
        colorScheme: colorScheme,
        scaffoldBackgroundColor: colorScheme.surface,
        cardTheme: CardThemeData(
          color: colorScheme.surfaceContainer,
          margin: EdgeInsets.zero,
          elevation: 0,
          shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(16)),
        ),
        inputDecorationTheme: InputDecorationTheme(
          filled: true,
          fillColor: colorScheme.surfaceContainer,
          border: OutlineInputBorder(
            borderRadius: BorderRadius.circular(14),
            borderSide: BorderSide.none,
          ),
          enabledBorder: OutlineInputBorder(
            borderRadius: BorderRadius.circular(14),
            borderSide: BorderSide(color: colorScheme.outline.withValues(alpha: 0.55)),
          ),
          focusedBorder: OutlineInputBorder(
            borderRadius: BorderRadius.circular(14),
            borderSide: BorderSide(color: colorScheme.primary),
          ),
        ),
      ),
      home: _loading
          ? const _LoadingView(label: 'Memuat sesi…')
          : _token == null
              ? SignInScreen(onSignedIn: _signedIn)
              : WiloShell(token: _token!, api: _api, onSignOut: _signOut),
    );
  }
}

class SignInScreen extends StatefulWidget {
  const SignInScreen({required this.onSignedIn, super.key});

  final Future<void> Function(String token) onSignedIn;

  @override
  State<SignInScreen> createState() => _SignInScreenState();
}

class _SignInScreenState extends State<SignInScreen> {
  final _emailController = TextEditingController();
  final _passwordController = TextEditingController();
  final _api = ApiClient();
  bool _busy = false;
  bool _showPassword = false;
  String? _error;

  @override
  void dispose() {
    _emailController.dispose();
    _passwordController.dispose();
    super.dispose();
  }

  Future<void> _submit() async {
    final email = _emailController.text.trim();
    final password = _passwordController.text;
    if (email.isEmpty || password.isEmpty) {
      setState(() => _error = 'Isi email dan kata sandi.');
      return;
    }
    setState(() {
      _busy = true;
      _error = null;
    });
    try {
      final token = await _api.signIn(email, password);
      await widget.onSignedIn(token);
    } on ApiException catch (error) {
      if (mounted) setState(() => _error = error.message);
    } catch (_) {
      if (mounted) setState(() => _error = 'Tidak dapat terhubung. Periksa koneksi lalu coba lagi.');
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final colors = Theme.of(context).colorScheme;
    return Scaffold(
      body: SafeArea(
        child: Center(
          child: SingleChildScrollView(
            padding: const EdgeInsets.all(24),
            child: ConstrainedBox(
              constraints: const BoxConstraints(maxWidth: 430),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  Icon(Icons.auto_awesome_outlined, size: 42, color: colors.primary),
                  const SizedBox(height: 24),
                  Text('Masuk ke Wilo', style: Theme.of(context).textTheme.headlineMedium),
                  const SizedBox(height: 8),
                  Text(
                    'Asisten kerja pribadi untuk tim Wilopo.',
                    style: Theme.of(context).textTheme.bodyLarge?.copyWith(color: colors.secondary),
                  ),
                  const SizedBox(height: 32),
                  TextField(
                    controller: _emailController,
                    keyboardType: TextInputType.emailAddress,
                    textInputAction: TextInputAction.next,
                    autofillHints: const [AutofillHints.username, AutofillHints.email],
                    decoration: const InputDecoration(
                      labelText: 'Email kerja',
                      prefixIcon: Icon(Icons.alternate_email),
                    ),
                    onSubmitted: (_) => FocusScope.of(context).nextFocus(),
                  ),
                  const SizedBox(height: 16),
                  TextField(
                    controller: _passwordController,
                    obscureText: !_showPassword,
                    autofillHints: const [AutofillHints.password],
                    textInputAction: TextInputAction.done,
                    decoration: InputDecoration(
                      labelText: 'Kata sandi',
                      prefixIcon: const Icon(Icons.lock_outline),
                      suffixIcon: IconButton(
                        tooltip: _showPassword ? 'Sembunyikan kata sandi' : 'Tampilkan kata sandi',
                        onPressed: () => setState(() => _showPassword = !_showPassword),
                        icon: Icon(_showPassword ? Icons.visibility_off_outlined : Icons.visibility_outlined),
                      ),
                    ),
                    onSubmitted: (_) => _submit(),
                  ),
                  if (_error != null) ...[
                    const SizedBox(height: 16),
                    _ErrorBanner(message: _error!),
                  ],
                  const SizedBox(height: 24),
                  FilledButton(
                    onPressed: _busy ? null : _submit,
                    child: _busy
                        ? const SizedBox.square(dimension: 20, child: CircularProgressIndicator(strokeWidth: 2))
                        : const Text('Masuk'),
                  ),
                  const SizedBox(height: 20),
                  Text(
                    'Gunakan akun yang sama dengan Open WebUI.',
                    textAlign: TextAlign.center,
                    style: Theme.of(context).textTheme.bodySmall?.copyWith(color: colors.secondary),
                  ),
                ],
              ),
            ),
          ),
        ),
      ),
    );
  }
}

enum _Gate { loading, unavailable, notStarted, error, ready }

class WiloShell extends StatefulWidget {
  const WiloShell({required this.token, required this.api, required this.onSignOut, super.key});

  final String token;
  final ApiClient api;
  final Future<void> Function() onSignOut;

  @override
  State<WiloShell> createState() => _WiloShellState();
}

class _WiloShellState extends State<WiloShell> {
  _Gate _gate = _Gate.loading;
  int _tab = 0;
  String? _chatId;
  String? _error;
  WiloStatus? _status;
  WiloActivity? _activity;
  ChatRecord? _chat;
  bool _activityBusy = false;

  @override
  void initState() {
    super.initState();
    _loadGate();
  }

  Future<void> _loadGate() async {
    setState(() {
      _gate = _Gate.loading;
      _error = null;
    });
    try {
      final chatId = await widget.api.createWiloChat(widget.token);
      _chatId = chatId;
      try {
        _status = await widget.api.getWiloConnections(widget.token);
      } on ApiException catch (error) {
        if (error.statusCode == 409) {
          if (mounted) setState(() => _gate = _Gate.notStarted);
          return;
        }
        rethrow;
      }
      await _loadReady();
    } on ApiException catch (error) {
      if (error.statusCode == 401) {
        await widget.onSignOut();
        return;
      }
      if (!mounted) return;
      setState(() {
        _gate = error.statusCode == 404 ? _Gate.unavailable : _Gate.error;
        _error = error.message;
      });
    } catch (_) {
      if (mounted) {
        setState(() {
          _gate = _Gate.error;
          _error = 'Tidak dapat memuat Wilo. Periksa koneksi lalu coba lagi.';
        });
      }
    }
  }

  Future<void> _startWilo() async {
    setState(() {
      _gate = _Gate.loading;
      _error = null;
    });
    try {
      _status = await widget.api.startWilo(widget.token);
      await _loadReady();
    } on ApiException catch (error) {
      await _handleActionError(error);
    } catch (_) {
      if (mounted) {
        setState(() {
          _gate = _Gate.error;
          _error = 'Tidak dapat memulai Wilo. Coba lagi.';
        });
      }
    }
  }

  Future<void> _loadReady() async {
    final chatId = _chatId;
    if (chatId == null) throw const ApiException(500, 'ID chat Wilo tidak tersedia.');
    final chat = await widget.api.getChat(widget.token, chatId);
    final activity = await widget.api.getActivity(widget.token);
    if (!mounted) return;
    setState(() {
      _chat = chat;
      _activity = activity;
      _gate = _Gate.ready;
    });
  }

  Future<void> _handleActionError(ApiException error) async {
    if (error.statusCode == 401) {
      await widget.onSignOut();
      return;
    }
    if (!mounted) return;
    setState(() {
      _gate = _Gate.error;
      _error = error.message;
    });
  }

  Future<void> _updateActivity(ActivityMutation mutation) async {
    if (_activityBusy) return;
    setState(() => _activityBusy = true);
    try {
      final activity = await widget.api.updateActivity(widget.token, mutation);
      if (mounted) setState(() => _activity = activity);
    } on ApiException catch (error) {
      await _handleActivityError(error);
    } catch (_) {
      if (mounted) _showActivityError('Aktivitas gagal diperbarui.');
    } finally {
      if (mounted) setState(() => _activityBusy = false);
    }
  }

  Future<void> _handleActivityError(ApiException error) async {
    if (error.statusCode == 401) {
      await widget.onSignOut();
      return;
    }
    if (mounted) _showActivityError(error.message);
  }

  void _showActivityError(String message) {
    ScaffoldMessenger.of(context)
      ..hideCurrentSnackBar()
      ..showSnackBar(SnackBar(content: Text(message)));
  }

  Future<void> _refreshChat() async {
    final chatId = _chatId;
    if (chatId == null) return;
    try {
      final chat = await widget.api.getChat(widget.token, chatId);
      if (mounted) setState(() => _chat = chat);
    } on ApiException catch (error) {
      if (error.statusCode == 401) await widget.onSignOut();
    }
  }

  @override
  Widget build(BuildContext context) {
    return switch (_gate) {
      _Gate.loading => const _LoadingView(label: 'Memuat Wilo…'),
      _Gate.unavailable => _GateView(
          icon: Icons.cloud_off_outlined,
          title: 'Wilo belum tersedia',
          message: _error ?? 'Akun ini belum mendapat akses Wilo.',
          primaryLabel: 'Coba lagi',
          onPrimary: _loadGate,
          onSignOut: widget.onSignOut,
        ),
      _Gate.notStarted => _GateView(
          icon: Icons.play_circle_outline,
          title: 'Mulai Wilo',
          message: 'Wilo siap dipakai. Mulai untuk menyiapkan ringkasan dan aktivitas pribadi.',
          primaryLabel: 'Mulai sekarang',
          onPrimary: _startWilo,
          onSignOut: widget.onSignOut,
        ),
      _Gate.error => _GateView(
          icon: Icons.error_outline,
          title: 'Wilo tidak dapat dimuat',
          message: _error ?? 'Terjadi kesalahan.',
          primaryLabel: 'Coba lagi',
          onPrimary: _loadGate,
          onSignOut: widget.onSignOut,
        ),
      _Gate.ready => _ReadyShell(
          tab: _tab,
          onTabChanged: (value) => setState(() => _tab = value),
          status: _status,
          activity: _activity!,
          chat: _chat!,
          token: widget.token,
          chatId: _chatId!,
          api: widget.api,
          activityBusy: _activityBusy,
          onActivityMutation: _updateActivity,
          onChatChanged: (chat) => setState(() => _chat = chat),
          onRefreshChat: _refreshChat,
          onSignOut: widget.onSignOut,
        ),
    };
  }
}

class _ReadyShell extends StatelessWidget {
  const _ReadyShell({
    required this.tab,
    required this.onTabChanged,
    required this.status,
    required this.activity,
    required this.chat,
    required this.token,
    required this.chatId,
    required this.api,
    required this.activityBusy,
    required this.onActivityMutation,
    required this.onChatChanged,
    required this.onRefreshChat,
    required this.onSignOut,
  });

  final int tab;
  final ValueChanged<int> onTabChanged;
  final WiloStatus? status;
  final WiloActivity activity;
  final ChatRecord chat;
  final String token;
  final String chatId;
  final ApiClient api;
  final bool activityBusy;
  final Future<void> Function(ActivityMutation mutation) onActivityMutation;
  final ValueChanged<ChatRecord> onChatChanged;
  final Future<void> Function() onRefreshChat;
  final Future<void> Function() onSignOut;

  @override
  Widget build(BuildContext context) {
    final labels = const ['Hari ini', 'Chat', 'Aktivitas'];
    return Scaffold(
      appBar: AppBar(
        title: Text(labels[tab]),
        actions: [
          IconButton(
            tooltip: 'Keluar',
            onPressed: onSignOut,
            icon: const Icon(Icons.logout_outlined),
          ),
        ],
      ),
      body: SafeArea(
        top: false,
        child: IndexedStack(
          index: tab,
          children: [
            TodayTab(status: status, chat: chat, activity: activity, onOpenChat: () => onTabChanged(1)),
            ChatTab(
              token: token,
              chatId: chatId,
              api: api,
              chat: chat,
              onChatChanged: onChatChanged,
              onRefreshChat: onRefreshChat,
            ),
            ActivityTab(
              activity: activity,
              busy: activityBusy,
              onMutation: onActivityMutation,
            ),
          ],
        ),
      ),
      bottomNavigationBar: NavigationBar(
        selectedIndex: tab,
        onDestinationSelected: onTabChanged,
        destinations: const [
          NavigationDestination(icon: Icon(Icons.today_outlined), selectedIcon: Icon(Icons.today), label: 'Hari ini'),
          NavigationDestination(icon: Icon(Icons.chat_bubble_outline), selectedIcon: Icon(Icons.chat_bubble), label: 'Chat'),
          NavigationDestination(icon: Icon(Icons.checklist_outlined), selectedIcon: Icon(Icons.checklist), label: 'Aktivitas'),
        ],
      ),
    );
  }
}

class TodayTab extends StatelessWidget {
  const TodayTab({required this.status, required this.chat, required this.activity, required this.onOpenChat, super.key});

  final WiloStatus? status;
  final ChatRecord chat;
  final WiloActivity activity;
  final VoidCallback onOpenChat;

  @override
  Widget build(BuildContext context) {
    final colors = Theme.of(context).colorScheme;
    final latest = chat.messages.lastWhere(
      (message) => !message.isUser && message.content.trim().isNotEmpty,
      orElse: () => const ChatMessage(id: '', role: 'assistant', content: ''),
    );
    final preview = latest.content.trim();
    return ListView(
      padding: const EdgeInsets.fromLTRB(20, 12, 20, 24),
        children: [
          Text('Ringkasan Wilo', style: Theme.of(context).textTheme.titleMedium),
          const SizedBox(height: 4),
          Text(
            status?.brief.label ?? 'Siap',
            style: Theme.of(context).textTheme.bodyMedium?.copyWith(color: colors.secondary),
          ),
          const SizedBox(height: 16),
          Card(
            child: InkWell(
              onTap: onOpenChat,
              borderRadius: BorderRadius.circular(16),
              child: Padding(
                padding: const EdgeInsets.all(18),
                child: preview.isEmpty
                    ? const _EmptyState(icon: Icons.forum_outlined, title: 'Belum ada pesan Wilo')
                    : Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          Row(
                            children: [
                              Icon(Icons.auto_awesome_outlined, size: 20, color: colors.primary),
                              const SizedBox(width: 8),
                              Text('Pesan terbaru', style: Theme.of(context).textTheme.titleSmall),
                              const Spacer(),
                              const Icon(Icons.chevron_right),
                            ],
                          ),
                          const SizedBox(height: 12),
                          Text(
                            preview,
                            maxLines: 5,
                            overflow: TextOverflow.ellipsis,
                            style: Theme.of(context).textTheme.bodyLarge,
                          ),
                        ],
                      ),
              ),
            ),
          ),
          const SizedBox(height: 24),
          Row(
            children: [
              Text('Tindak lanjut', style: Theme.of(context).textTheme.titleMedium),
              const Spacer(),
              Text('${activity.openItems.length} terbuka', style: Theme.of(context).textTheme.bodySmall?.copyWith(color: colors.secondary)),
            ],
          ),
          const SizedBox(height: 12),
          if (activity.openItems.isEmpty)
            const Card(
              child: Padding(
                padding: EdgeInsets.all(18),
                child: _EmptyState(icon: Icons.check_circle_outline, title: 'Tidak ada tindak lanjut terbuka'),
              ),
            )
          else
            ...activity.openItems.take(5).map(
                  (item) => Padding(
                    padding: const EdgeInsets.only(bottom: 8),
                    child: Card(
                      child: ListTile(
                        leading: const Icon(Icons.radio_button_unchecked),
                        title: Text(item.text),
                        trailing: const Icon(Icons.chevron_right),
                        onTap: onOpenChat,
                      ),
                    ),
                  ),
                ),
      ],
    );
  }
}

class ChatTab extends StatefulWidget {
  const ChatTab({
    required this.token,
    required this.chatId,
    required this.api,
    required this.chat,
    required this.onChatChanged,
    required this.onRefreshChat,
    super.key,
  });

  final String token;
  final String chatId;
  final ApiClient api;
  final ChatRecord chat;
  final ValueChanged<ChatRecord> onChatChanged;
  final Future<void> Function() onRefreshChat;

  @override
  State<ChatTab> createState() => _ChatTabState();
}

class _ChatTabState extends State<ChatTab> {
  final _composer = TextEditingController();
  final _scrollController = ScrollController();
  bool _sending = false;
  String? _error;

  @override
  void dispose() {
    _composer.dispose();
    _scrollController.dispose();
    super.dispose();
  }

  Future<void> _send() async {
    final text = _composer.text.trim();
    if (text.isEmpty || _sending) return;
    _composer.clear();
    final userMessage = ChatMessage(
      id: 'mobile-user-${DateTime.now().microsecondsSinceEpoch}',
      role: 'user',
      content: text,
    );
    final assistantId = 'mobile-assistant-${DateTime.now().microsecondsSinceEpoch}';
    final requestMessages = [...widget.chat.messages, userMessage];
    var messages = [...requestMessages, ChatMessage(id: assistantId, role: 'assistant', content: '', done: false)];
    setState(() {
      _sending = true;
      _error = null;
    });
    widget.onChatChanged(ChatRecord(id: widget.chat.id, messages: messages));
    try {
      var reply = '';
      await for (final chunk in widget.api.sendMessage(
        widget.token,
        widget.chatId,
        requestMessages,
        userMessageId: userMessage.id,
        assistantMessageId: assistantId,
      )) {
        reply += chunk;
        messages = [
          ...requestMessages,
          ChatMessage(id: assistantId, role: 'assistant', content: reply, done: false),
        ];
        widget.onChatChanged(ChatRecord(id: widget.chat.id, messages: messages));
      }
      await widget.onRefreshChat();
    } on ApiException catch (error) {
      if (mounted) setState(() => _error = error.message);
    } catch (_) {
      if (mounted) setState(() => _error = 'Pesan gagal dikirim. Coba lagi.');
    } finally {
      if (mounted) setState(() => _sending = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final messages = widget.chat.messages;
    return Column(
      children: [
        Expanded(
          child: messages.isEmpty
              ? const _EmptyState(
                  icon: Icons.chat_bubble_outline,
                  title: 'Belum ada percakapan',
                  message: 'Kirim pesan untuk mulai berbicara dengan Wilo.',
                )
              : ListView.builder(
                  controller: _scrollController,
                  padding: const EdgeInsets.fromLTRB(16, 12, 16, 16),
                  itemCount: messages.length,
                  itemBuilder: (context, index) => _MessageBubble(message: messages[index]),
                ),
        ),
        if (_error != null) Padding(padding: const EdgeInsets.fromLTRB(16, 0, 16, 8), child: _ErrorBanner(message: _error!)),
        SafeArea(
          top: false,
          child: Padding(
            padding: const EdgeInsets.fromLTRB(12, 8, 12, 12),
            child: Row(
              crossAxisAlignment: CrossAxisAlignment.end,
              children: [
                Expanded(
                  child: TextField(
                    controller: _composer,
                    minLines: 1,
                    maxLines: 5,
                    textInputAction: TextInputAction.newline,
                    decoration: const InputDecoration(
                      hintText: 'Tulis pesan ke Wilo',
                      contentPadding: EdgeInsets.symmetric(horizontal: 16, vertical: 12),
                    ),
                    onSubmitted: (_) {},
                  ),
                ),
                const SizedBox(width: 8),
                IconButton.filled(
                  tooltip: 'Kirim pesan',
                  onPressed: _sending ? null : _send,
                  icon: _sending
                      ? const SizedBox.square(dimension: 20, child: CircularProgressIndicator(strokeWidth: 2))
                      : const Icon(Icons.arrow_upward),
                ),
              ],
            ),
          ),
        ),
      ],
    );
  }
}

class ActivityTab extends StatefulWidget {
  const ActivityTab({required this.activity, required this.busy, required this.onMutation, super.key});

  final WiloActivity activity;
  final bool busy;
  final Future<void> Function(ActivityMutation mutation) onMutation;

  @override
  State<ActivityTab> createState() => _ActivityTabState();
}

class _ActivityTabState extends State<ActivityTab> {
  final _controller = TextEditingController();

  @override
  void dispose() {
    _controller.dispose();
    super.dispose();
  }

  Future<void> _add() async {
    final text = _controller.text.trim();
    if (text.isEmpty || widget.busy) return;
    _controller.clear();
    await widget.onMutation(ActivityMutation.add(text));
  }

  @override
  Widget build(BuildContext context) {
    final open = widget.activity.openItems;
    final done = widget.activity.completedItems;
    return Column(
      children: [
        Expanded(
          child: (open.isEmpty && done.isEmpty)
              ? const _EmptyState(
                  icon: Icons.checklist_outlined,
                  title: 'Belum ada aktivitas',
                  message: 'Tambahkan tindak lanjut yang ingin Wilo ingat.',
                )
              : ListView(
                  padding: const EdgeInsets.fromLTRB(16, 12, 16, 20),
                  children: [
                    if (open.isNotEmpty) ...[
                      Text('Terbuka', style: Theme.of(context).textTheme.titleMedium),
                      const SizedBox(height: 8),
                      ...open.map((item) => _ActivityRow(item: item, busy: widget.busy, onMutation: widget.onMutation)),
                    ],
                    if (done.isNotEmpty) ...[
                      const SizedBox(height: 20),
                      Text('Selesai', style: Theme.of(context).textTheme.titleMedium),
                      const SizedBox(height: 8),
                      ...done.map((item) => _ActivityRow(item: item, busy: widget.busy, onMutation: widget.onMutation)),
                    ],
                  ],
                ),
        ),
        SafeArea(
          top: false,
          child: Padding(
            padding: const EdgeInsets.fromLTRB(12, 8, 12, 12),
            child: Row(
              children: [
                Expanded(
                  child: TextField(
                    controller: _controller,
                    textInputAction: TextInputAction.done,
                    decoration: const InputDecoration(hintText: 'Tambah tindak lanjut'),
                    onSubmitted: (_) => _add(),
                  ),
                ),
                const SizedBox(width: 8),
                IconButton.filled(
                  tooltip: 'Tambah tindak lanjut',
                  onPressed: widget.busy ? null : _add,
                  icon: const Icon(Icons.add),
                ),
              ],
            ),
          ),
        ),
      ],
    );
  }
}

class _ActivityRow extends StatelessWidget {
  const _ActivityRow({required this.item, required this.busy, required this.onMutation});

  final ActivityItem item;
  final bool busy;
  final Future<void> Function(ActivityMutation mutation) onMutation;

  @override
  Widget build(BuildContext context) {
    return Card(
      margin: const EdgeInsets.only(bottom: 8),
      child: ListTile(
        contentPadding: const EdgeInsets.only(left: 4, right: 4),
        leading: Checkbox(
          value: item.done,
          onChanged: busy ? null : (done) => onMutation(ActivityMutation.toggle(item.id, done ?? false)),
        ),
        title: Text(
          item.text,
          style: item.done ? const TextStyle(decoration: TextDecoration.lineThrough) : null,
        ),
        trailing: IconButton(
          tooltip: 'Hapus tindak lanjut',
          onPressed: busy ? null : () => onMutation(ActivityMutation.remove(item.id)),
          icon: const Icon(Icons.delete_outline),
        ),
      ),
    );
  }
}

class _MessageBubble extends StatelessWidget {
  const _MessageBubble({required this.message});

  final ChatMessage message;

  @override
  Widget build(BuildContext context) {
    final colors = Theme.of(context).colorScheme;
    final isUser = message.isUser;
    return Align(
      alignment: isUser ? Alignment.centerRight : Alignment.centerLeft,
      child: Container(
        constraints: const BoxConstraints(maxWidth: 680),
        margin: const EdgeInsets.only(bottom: 12),
        padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 12),
        decoration: BoxDecoration(
          color: isUser ? colors.surfaceContainerHighest : colors.surfaceContainer,
          borderRadius: BorderRadius.circular(18),
        ),
        child: SelectableText(message.content),
      ),
    );
  }
}

class _GateView extends StatelessWidget {
  const _GateView({
    required this.icon,
    required this.title,
    required this.message,
    required this.primaryLabel,
    required this.onPrimary,
    required this.onSignOut,
  });

  final IconData icon;
  final String title;
  final String message;
  final String primaryLabel;
  final VoidCallback onPrimary;
  final Future<void> Function() onSignOut;

  @override
  Widget build(BuildContext context) {
    final colors = Theme.of(context).colorScheme;
    return Scaffold(
      body: SafeArea(
        child: Center(
          child: Padding(
            padding: const EdgeInsets.all(24),
            child: ConstrainedBox(
              constraints: const BoxConstraints(maxWidth: 430),
              child: Column(
                mainAxisAlignment: MainAxisAlignment.center,
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  Icon(icon, size: 48, color: colors.secondary),
                  const SizedBox(height: 20),
                  Text(title, textAlign: TextAlign.center, style: Theme.of(context).textTheme.headlineSmall),
                  const SizedBox(height: 10),
                  Text(message, textAlign: TextAlign.center, style: Theme.of(context).textTheme.bodyLarge?.copyWith(color: colors.secondary)),
                  const SizedBox(height: 28),
                  FilledButton(onPressed: onPrimary, child: Text(primaryLabel)),
                  const SizedBox(height: 8),
                  TextButton(onPressed: onSignOut, child: const Text('Keluar')),
                ],
              ),
            ),
          ),
        ),
      ),
    );
  }
}

class _LoadingView extends StatelessWidget {
  const _LoadingView({required this.label});

  final String label;

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      body: SafeArea(
        child: Center(
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              const CircularProgressIndicator(),
              const SizedBox(height: 16),
              Text(label),
            ],
          ),
        ),
      ),
    );
  }
}

class _ErrorBanner extends StatelessWidget {
  const _ErrorBanner({required this.message});

  final String message;

  @override
  Widget build(BuildContext context) {
    final colors = Theme.of(context).colorScheme;
    return Container(
      width: double.infinity,
      padding: const EdgeInsets.all(12),
      decoration: BoxDecoration(
        color: colors.errorContainer,
        borderRadius: BorderRadius.circular(12),
      ),
      child: Text(message, style: TextStyle(color: colors.onErrorContainer)),
    );
  }
}

class _EmptyState extends StatelessWidget {
  const _EmptyState({required this.icon, required this.title, this.message});

  final IconData icon;
  final String title;
  final String? message;

  @override
  Widget build(BuildContext context) {
    final colors = Theme.of(context).colorScheme;
    return Center(
      child: Padding(
        padding: const EdgeInsets.all(32),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Icon(icon, size: 36, color: colors.secondary),
            const SizedBox(height: 12),
            Text(title, textAlign: TextAlign.center, style: Theme.of(context).textTheme.titleMedium),
            if (message != null) ...[
              const SizedBox(height: 6),
              Text(message!, textAlign: TextAlign.center, style: Theme.of(context).textTheme.bodyMedium?.copyWith(color: colors.secondary)),
            ],
          ],
        ),
      ),
    );
  }
}
