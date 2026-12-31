enum WiloBrief { newUser, enabled, paused }

WiloBrief parseWiloBrief(Object? value) {
  switch (value) {
    case 'enabled':
      return WiloBrief.enabled;
    case 'paused':
      return WiloBrief.paused;
    case 'new':
    default:
      return WiloBrief.newUser;
  }
}

extension WiloBriefLabel on WiloBrief {
  String get label => switch (this) {
        WiloBrief.enabled => 'Aktif',
        WiloBrief.paused => 'Dijeda',
        WiloBrief.newUser => 'Belum dimulai',
      };
}

class WiloAction {
  const WiloAction({required this.toolkit, required this.action});

  final String toolkit;
  final String action;

  factory WiloAction.fromJson(Map<String, dynamic> json) => WiloAction(
        toolkit: json['toolkit']?.toString() ?? '',
        action: json['action']?.toString() ?? '',
      );
}

class WiloStatus {
  const WiloStatus({required this.brief, required this.actions});

  final WiloBrief brief;
  final List<WiloAction> actions;

  factory WiloStatus.fromJson(Map<String, dynamic> json) => WiloStatus(
        brief: parseWiloBrief(json['wilo_brief']),
        actions: _mapList(json['actions'], WiloAction.fromJson),
      );
}

class ActivityItem {
  const ActivityItem({required this.id, required this.text, required this.done});

  final String id;
  final String text;
  final bool done;

  factory ActivityItem.fromJson(Map<String, dynamic> json) => ActivityItem(
        id: json['id']?.toString() ?? '',
        text: json['text']?.toString() ?? '',
        done: json['done'] == true,
      );
}

class WiloActivity {
  const WiloActivity({
    required this.items,
    this.lastAt,
    this.result,
    required this.running,
    this.nextAt,
  });

  final List<ActivityItem> items;
  final DateTime? lastAt;
  final String? result;
  final bool running;
  final DateTime? nextAt;

  factory WiloActivity.fromJson(Map<String, dynamic> json) => WiloActivity(
        items: _mapList(json['items'], ActivityItem.fromJson),
        lastAt: _dateFromSeconds(json['last_at']),
        result: json['result']?.toString(),
        running: json['running'] == true,
        nextAt: _dateFromSeconds(json['next_at']),
      );

  List<ActivityItem> get openItems => items.where((item) => !item.done).toList(growable: false);
  List<ActivityItem> get completedItems => items.where((item) => item.done).toList(growable: false);
}

class ActivityMutation {
  const ActivityMutation._({this.text, this.id, this.done, this.remove});

  factory ActivityMutation.add(String text) => ActivityMutation._(text: text);
  factory ActivityMutation.toggle(String id, bool done) => ActivityMutation._(id: id, done: done);
  factory ActivityMutation.remove(String id) => ActivityMutation._(remove: id);

  final String? text;
  final String? id;
  final bool? done;
  final String? remove;

  Map<String, dynamic> toJson() {
    if (text != null) return {'text': text};
    if (remove != null) return {'remove': remove};
    return {'id': id, 'done': done};
  }
}

class ChatMessage {
  const ChatMessage({
    required this.id,
    required this.role,
    required this.content,
    this.timestamp,
    this.done = true,
  });

  final String id;
  final String role;
  final String content;
  final DateTime? timestamp;
  final bool done;

  bool get isUser => role == 'user';

  factory ChatMessage.fromJson(Map<String, dynamic> json) => ChatMessage(
        id: json['id']?.toString() ?? '',
        role: json['role']?.toString() ?? 'assistant',
        content: messageContent(json['content']),
        timestamp: _dateFromSeconds(json['timestamp']),
        done: json['done'] != false,
      );
}

class ChatRecord {
  const ChatRecord({required this.id, required this.messages});

  final String id;
  final List<ChatMessage> messages;

  factory ChatRecord.fromJson(Map<String, dynamic> json) {
    final chat = _asMap(json['chat']);
    final history = _asMap(chat['history']);
    final messages = _asMap(history['messages']);
    final currentId = history['currentId']?.toString();
    final ordered = orderedMessageMaps(messages, currentId);
    final directMessages = chat['messages'];
    final fallback = directMessages is List
        ? directMessages.whereType<Map>().map((row) => Map<String, dynamic>.from(row)).toList(growable: false)
        : const <Map<String, dynamic>>[];
    return ChatRecord(
      id: json['id']?.toString() ?? '',
      messages: (ordered.isEmpty ? fallback : ordered).map(ChatMessage.fromJson).toList(growable: false),
    );
  }
}

String messageContent(Object? value) {
  if (value is String) return value;
  if (value is List) {
    return value.map((part) {
      if (part is String) return part;
      if (part is Map) return part['text']?.toString() ?? part['content']?.toString() ?? '';
      return '';
    }).join();
  }
  return value?.toString() ?? '';
}

List<Map<String, dynamic>> orderedMessageMaps(Map<String, dynamic> messages, String? currentId) {
  if (messages.isEmpty) return const [];
  if (currentId == null || !messages.containsKey(currentId)) {
    return messages.values.map(_asMap).toList(growable: false);
  }

  final chain = <Map<String, dynamic>>[];
  final seen = <String>{};
  String? id = currentId;
  while (id != null && seen.add(id) && messages.containsKey(id)) {
    final message = _asMap(messages[id]);
    chain.add(message);
    id = message['parentId']?.toString();
  }
  return chain.reversed.toList(growable: false);
}

DateTime? _dateFromSeconds(Object? value) {
  if (value is num) return DateTime.fromMillisecondsSinceEpoch((value * 1000).round());
  return null;
}

Map<String, dynamic> _asMap(Object? value) {
  if (value is Map<String, dynamic>) return value;
  if (value is Map) return Map<String, dynamic>.from(value);
  return <String, dynamic>{};
}

List<T> _mapList<T>(Object? value, T Function(Map<String, dynamic>) parse) {
  if (value is! List) return const [];
  return value.whereType<Map>().map((row) => parse(Map<String, dynamic>.from(row))).toList(growable: false);
}
