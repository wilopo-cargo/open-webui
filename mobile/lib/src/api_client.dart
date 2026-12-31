import 'dart:convert';

import 'package:http/http.dart' as http;

import 'models.dart';
import 'sse_parser.dart';

const String wiloBaseUrl = String.fromEnvironment(
  'WILO_BASE_URL',
  defaultValue: 'https://ai.wilopocargo.com',
);

class ApiException implements Exception {
  const ApiException(this.statusCode, this.message);

  final int statusCode;
  final String message;

  @override
  String toString() => message;
}

class ApiClient {
  ApiClient({String baseUrl = wiloBaseUrl, http.Client? client})
      : _baseUrl = Uri.parse(baseUrl.endsWith('/') ? baseUrl : '$baseUrl/'),
        _client = client ?? http.Client();

  final Uri _baseUrl;
  final http.Client _client;

  Uri _uri(String path) => _baseUrl.resolve(path.startsWith('/') ? path.substring(1) : path);

  Future<String> signIn(String email, String password) async {
    final response = await _request(
      'POST',
      '/api/v1/auths/signin',
      body: {'email': email.trim(), 'password': password},
    );
    final token = response['token'];
    if (token is! String || token.isEmpty) {
      throw const ApiException(500, 'Respons masuk tidak memiliki token.');
    }
    return token;
  }

  Future<String> createWiloChat(String token) async {
    final response = await _request('POST', '/api/v1/chats/wilo', token: token);
    final id = response['id'];
    if (id is! String || id.isEmpty) {
      throw const ApiException(500, 'Respons Wilo tidak valid.');
    }
    return id;
  }

  Future<WiloStatus> getWiloConnections(String token) async =>
      WiloStatus.fromJson(await _request('GET', '/api/v1/chats/wilo/connections', token: token));

  Future<WiloStatus> startWilo(String token) async =>
      WiloStatus.fromJson(await _request('POST', '/api/v1/chats/wilo/start', token: token));

  Future<WiloActivity> getActivity(String token) async =>
      WiloActivity.fromJson(await _request('GET', '/api/v1/chats/wilo/activity?teams=true', token: token));

  Future<WiloActivity> updateActivity(String token, ActivityMutation mutation) async => WiloActivity.fromJson(
        await _request(
          'POST',
          '/api/v1/chats/wilo/activity',
          token: token,
          body: mutation.toJson(),
        ),
      );

  Future<ChatRecord> getChat(String token, String chatId) async =>
      ChatRecord.fromJson(await _request('GET', '/api/v1/chats/${Uri.encodeComponent(chatId)}', token: token));

  Stream<String> sendMessage(
    String token,
    String chatId,
    List<ChatMessage> messages, {
    required String userMessageId,
    required String assistantMessageId,
  }) async* {
    final userIndex = messages.lastIndexWhere((message) => message.isUser);
    final userMessage = userIndex >= 0 ? messages[userIndex] : null;
    final parentId = userIndex > 0 ? messages[userIndex - 1].id : null;
    final request = http.Request('POST', _uri('/api/chat/completions'))
      ..headers.addAll({
        'Accept': 'text/event-stream',
        'Content-Type': 'application/json',
        'Authorization': 'Bearer $token',
      })
      ..body = jsonEncode({
        'model': 'wilo',
        'chat_id': chatId,
        'id': assistantMessageId,
        'parent_id': parentId,
        'stream': true,
        'messages': messages
            .map((message) => {
                  'id': message.id,
                  'role': message.role,
                  'content': message.content,
                })
            .toList(growable: false),
        if (userMessage != null)
          'user_message': {
            'id': userMessageId,
            'parentId': parentId,
            'childrenIds': [assistantMessageId],
            'role': 'user',
            'content': userMessage.content,
          },
      });

    final response = await _client.send(request);
    if (response.statusCode < 200 || response.statusCode >= 300) {
      throw await _streamException(response);
    }

    final parser = SseParser();
    await for (final chunk in response.stream.transform(utf8.decoder)) {
      for (final delta in parser.add(chunk)) {
        if (delta.error != null) throw ApiException(502, delta.error!);
        if (delta.done) return;
        if (delta.text.isNotEmpty) yield delta.text;
      }
    }
    for (final delta in parser.finish()) {
      if (delta.error != null) throw ApiException(502, delta.error!);
      if (delta.done) return;
      if (delta.text.isNotEmpty) yield delta.text;
    }
  }

  Future<Map<String, dynamic>> _request(
    String method,
    String path, {
    String? token,
    Map<String, dynamic>? body,
  }) async {
    final request = http.Request(method, _uri(path))
      ..headers.addAll({
        'Accept': 'application/json',
        if (body != null) 'Content-Type': 'application/json',
        if (token != null) 'Authorization': 'Bearer $token',
      });
    if (body != null) request.body = jsonEncode(body);

    final response = await _client.send(request);
    final bytes = await response.stream.toBytes();
    final text = utf8.decode(bytes);
    final data = text.isEmpty ? <String, dynamic>{} : _decodeMap(text);
    if (response.statusCode < 200 || response.statusCode >= 300) {
      throw ApiException(response.statusCode, _errorMessage(data, response.statusCode));
    }
    return data;
  }

  Future<ApiException> _streamException(http.StreamedResponse response) async {
    final body = utf8.decode(await response.stream.toBytes());
    final data = body.isEmpty ? <String, dynamic>{} : _decodeMap(body);
    return ApiException(response.statusCode, _errorMessage(data, response.statusCode));
  }

  Map<String, dynamic> _decodeMap(String text) {
    try {
      final decoded = jsonDecode(text);
      return decoded is Map ? Map<String, dynamic>.from(decoded) : <String, dynamic>{};
    } on FormatException {
      return <String, dynamic>{};
    }
  }

  String _errorMessage(Map<String, dynamic> data, int statusCode) {
    final detail = data['detail'];
    if (detail is String && detail.isNotEmpty) return detail;
    final error = data['error'];
    if (error is Map && error['message'] is String) return error['message'] as String;
    return switch (statusCode) {
      401 => 'Sesi habis. Masuk lagi untuk melanjutkan.',
      404 => 'Wilo tidak tersedia untuk akun ini.',
      409 => 'Wilo belum siap digunakan.',
      _ => 'Permintaan gagal. Coba lagi.',
    };
  }

  void close() => _client.close();
}
