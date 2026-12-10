import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import 'package:flutter_webrtc/flutter_webrtc.dart';
import 'package:http/http.dart' as http;
import 'package:shared_preferences/shared_preferences.dart';
import 'package:sip_ua/sip_ua.dart';

import '../models/intercom_models.dart';

class IntercomService extends ChangeNotifier implements SipUaHelperListener {
  final SIPUAHelper _helper = SIPUAHelper();
  final RTCVideoRenderer remoteRenderer = RTCVideoRenderer();

  ApartmentConfig? config;
  RegistrationStateEnum registrationState = RegistrationStateEnum.NONE;
  TransportStateEnum transportState = TransportStateEnum.NONE;
  Call? activeCall;
  CallStateEnum callState = CallStateEnum.NONE;

  bool isDoorUnlockedFeedback = false;
  bool isSpeakerOn = true;
  bool isMicMuted = false;
  String? lastUnlockedCode;
  String? lastErrorMessage;
  String? fcmTokenCache;

  List<AccessEvent> history = [];
  int callDurationSeconds = 0;
  Timer? _callTimer;
  Timer? _reconnectTimer;
  RTCPeerConnection? _boundPc;
  MediaStream? _syntheticRemoteStream;
  bool _currentCallWasAnswered = false;
  bool _currentCallIsOutgoing = false;

  bool get isRegistered =>
      registrationState == RegistrationStateEnum.REGISTERED;

  bool get hasActiveCall =>
      activeCall != null &&
      callState != CallStateEnum.ENDED &&
      callState != CallStateEnum.FAILED;

  bool get isIncomingRinging =>
      hasActiveCall &&
      (callState == CallStateEnum.PROGRESS ||
          callState == CallStateEnum.CALL_INITIATION) &&
      activeCall?.direction == Direction.incoming;

  String get formattedCallDuration {
    final m = (callDurationSeconds ~/ 60).toString().padLeft(2, '0');
    final s = (callDurationSeconds % 60).toString().padLeft(2, '0');
    return '$m:$s';
  }

  Future<void> init() async {
    await remoteRenderer.initialize();
    _helper.addSipUaHelperListener(this);
    await _loadHistory();
    await loadSavedConfig();
  }

  Future<void> _loadHistory() async {
    final prefs = await SharedPreferences.getInstance();
    final raw = prefs.getString('intercom_history');
    if (raw != null && raw.isNotEmpty) {
      try {
        final decoded = jsonDecode(raw) as List<dynamic>;
        history = decoded
            .map((e) => AccessEvent.fromJson(e as Map<String, dynamic>))
            .toList();
      } catch (_) {
        history = [];
      }
    }
  }

  Future<void> _recordEvent(
    AccessEventType type,
    String title,
    String subtitle,
  ) async {
    final evt = AccessEvent(
      id: DateTime.now().microsecondsSinceEpoch.toString(),
      type: type,
      title: title,
      subtitle: subtitle,
      timestamp: DateTime.now(),
    );
    history = [evt, ...history].take(50).toList();
    notifyListeners();
    try {
      final prefs = await SharedPreferences.getInstance();
      await prefs.setString(
        'intercom_history',
        jsonEncode(history.map((e) => e.toJson()).toList()),
      );
    } catch (_) {}
  }

  Future<void> clearHistory() async {
    history = [];
    notifyListeners();
    final prefs = await SharedPreferences.getInstance();
    await prefs.remove('intercom_history');
  }

  Future<void> loadSavedConfig() async {
    final prefs = await SharedPreferences.getInstance();
    final raw = prefs.getString('apartment_config');
    if (raw != null && raw.isNotEmpty) {
      config = ApartmentConfig.fromJson(jsonDecode(raw));
      notifyListeners();
      await connectSip();
    }
  }

  /// Descarga la configuración escaneada desde el Código QR del Panel Web
  Future<void> configureFromQrUrl(String qrUrl, {String? fcmToken}) async {
    final resp =
        await http.get(Uri.parse(qrUrl)).timeout(const Duration(seconds: 8));
    if (resp.statusCode != 200) {
      throw Exception(
          'Error descargando configuración QR (HTTP ${resp.statusCode})');
    }
    final data = jsonDecode(resp.body) as Map<String, dynamic>;
    config = ApartmentConfig.fromJson(data);
    await _persistAndConnect(fcmToken: fcmToken);
  }

  /// Guarda configuración manual ingresada desde Ajustes
  Future<void> saveManualConfig(ApartmentConfig newConfig,
      {String? fcmToken}) async {
    config = newConfig;
    await _persistAndConnect(fcmToken: fcmToken ?? fcmTokenCache);
  }

  Future<void> _persistAndConnect({String? fcmToken}) async {
    if (config == null) return;
    final prefs = await SharedPreferences.getInstance();
    await prefs.setString('apartment_config', jsonEncode(config!.toJson()));
    lastErrorMessage = null;
    notifyListeners();

    await connectSip();
    final tokenToUse = fcmToken ?? fcmTokenCache;
    if (tokenToUse != null && tokenToUse.isNotEmpty) {
      await registerPushTokenOnVps(tokenToUse);
    }
  }

  /// Registra el token FCM/APNs en el VPS (/etc/asterisk/push_devices.json)
  Future<void> registerPushTokenOnVps(String fcmToken) async {
    fcmTokenCache = fcmToken;
    if (config == null || fcmToken.isEmpty) return;
    try {
      await http
          .post(
            Uri.parse(config!.pushRegisterUrl),
            headers: {'Content-Type': 'application/json'},
            body: jsonEncode({
              'exten': config!.exten,
              'password': config!.password,
              'fcm_token': fcmToken,
              'platform': Platform.isIOS ? 'ios' : 'android',
            }),
          )
          .timeout(const Duration(seconds: 6));
    } catch (_) {}
  }

  Future<void> connectSip() async {
    final cfg = config;
    if (cfg == null) return;
    _reconnectTimer?.cancel();
    lastErrorMessage = null;

    final settings = UaSettings()
      ..transportType = TransportType.WS
      ..webSocketUrl = cfg.wsUrl
      ..webSocketSettings.allowBadCertificate = true
      ..uri = 'sip:${cfg.exten}-webrtc@${cfg.sipHost}'
      ..authorizationUser = cfg.exten
      ..password = cfg.password
      ..displayName = 'Depto ${cfg.exten}'
      ..userAgent = 'PorteroIP-Pro/1.1.1'
      ..dtmfMode = DtmfMode.RFC2833
      ..sessionTimers = false
      ..iceGatheringTimeout = 2000
      ..iceServers = [
        {'urls': 'stun:stun.l.google.com:19302'},
        {'urls': 'stun:stun1.l.google.com:19302'},
      ];

    try {
      // Timeout de 15 segundos para la conexión WebSocket/SIP
      await _helper.start(settings).timeout(const Duration(seconds: 15));
    } on TimeoutException {
      lastErrorMessage = 'Tiempo de espera agotado conectando al servidor SIP/WSS';
      notifyListeners();
    } catch (e) {
      lastErrorMessage = 'Error conectando WSS: $e';
      notifyListeners();
    }
  }

  /// Compacta la sección m=video del SDP local dejando sólo H.264 (evita PJ_ETOOMANY en Asterisk)
  static String _compactVideoSdpString(String sdp) {
    if (sdp.isEmpty) return sdp;
    final sections = sdp.split(RegExp(r'(?=^m=)', multiLine: true));
    final rtpmapH264 =
        RegExp(r'^a=rtpmap:(\d+)\s+H264\/90000', caseSensitive: false);
    final ptAttr = RegExp(r'^a=(?:rtpmap|fmtp|rtcp-fb):(\d+)\b');
    final ipv6Cand = RegExp(r'^a=candidate:.*:[0-9a-fA-F:]+\s');

    return sections.map((sec) {
      if (sec.startsWith('v=')) return sec;
      final lines = sec
          .split(RegExp(r'\r?\n'))
          .where((l) => !ipv6Cand.hasMatch(l))
          .toList();
      if (!sec.startsWith('m=video ')) return lines.join('\r\n');

      final h264Pts = <String>[];
      final preferredPts = <String>[];
      for (final line in lines) {
        final m = rtpmapH264.firstMatch(line);
        if (m != null) {
          final pt = m.group(1)!;
          h264Pts.add(pt);
          final hasBaseline = lines.any((x) =>
              x.startsWith('a=fmtp:$pt ') &&
              x.toLowerCase().contains('profile-level-id=42001f') &&
              x.contains('packetization-mode=1'));
          final hasMain = lines.any((x) =>
              x.startsWith('a=fmtp:$pt ') &&
              x.toLowerCase().contains('profile-level-id=4d001f') &&
              x.contains('packetization-mode=1'));
          if (hasBaseline) preferredPts.add(pt);
          else if (hasMain) preferredPts.add(pt);
        }
      }
      if (h264Pts.isEmpty) return lines.join('\r\n');

      final ptSet = h264Pts.toSet();
      final orderedPts = <String>[
        ...preferredPts,
        ...h264Pts.where((p) => !preferredPts.contains(p)),
      ];

      final out = <String>[];
      for (final l in lines) {
        if (l.startsWith('m=video ')) {
          final parts = l.split(' ');
          if (parts.length >= 4) {
            out.add('${parts.sublist(0, 3).join(' ')} ${orderedPts.join(' ')}');
            continue;
          }
        }
        final pm = ptAttr.firstMatch(l);
        if (pm != null && !ptSet.contains(pm.group(1))) continue;
        if (l.startsWith('a=extmap:')) continue;
        out.add(l);
      }
      return out.join('\r\n');
    }).join('');
  }

  Future<RTCSessionDescription> _compactSdpModifier(
      RTCSessionDescription desc) async {
    final raw = desc.sdp;
    if (raw == null || raw.isEmpty) return desc;
    return RTCSessionDescription(_compactVideoSdpString(raw), desc.type);
  }

  Map<String, dynamic> _prepareVideoCallOptions({required bool isAnswer}) {
    final opts = _helper.buildCallOptions(false);
    final pcConfig =
        (opts['pcConfig'] as Map<String, dynamic>?) ?? <String, dynamic>{};
    pcConfig['bundlePolicy'] = 'max-compat';
    opts['pcConfig'] = pcConfig;
    opts['mediaConstraints'] = <String, dynamic>{
      'audio': true,
      'video': false,
    };

    final modifiers =
        <Future<RTCSessionDescription> Function(RTCSessionDescription)>[
      _compactSdpModifier,
    ];

    final key = isAnswer ? 'rtcAnswerConstraints' : 'rtcOfferConstraints';
    opts[key] = <String, dynamic>{
      'mandatory': <String, dynamic>{
        'OfferToReceiveAudio': true,
        'OfferToReceiveVideo': true,
      },
      'optional': <dynamic>[],
      'offerModifiers': modifiers,
    };
    return opts;
  }

  Future<MediaStream?> _acquireAudioOnlyStream() async {
    try {
      return await navigator.mediaDevices.getUserMedia(<String, dynamic>{
        'audio': true,
        'video': false,
      });
    } catch (_) {
      return null;
    }
  }

  Future<void> _attachRemoteVideoTrack(MediaStreamTrack track) async {
    if (track.kind != 'video') return;
    final current = remoteRenderer.srcObject;
    if (current != null &&
        current.getVideoTracks().any((t) => t.id == track.id)) {
      return;
    }
    try {
      final stream =
          _syntheticRemoteStream ?? await createLocalMediaStream('kd9203_remote');
      _syntheticRemoteStream = stream;
      await stream.addTrack(track);
      remoteRenderer.srcObject = stream;
      await Helper.setSpeakerphoneOn(isSpeakerOn);
      notifyListeners();
    } catch (_) {}
  }

  Future<void> _bindCallPeerConnection(Call call) async {
    final pc = call.peerConnection;
    if (pc == null) return;
    if (!identical(pc, _boundPc)) {
      _boundPc = pc;
      final prevOnTrack = pc.onTrack;
      pc.onTrack = (RTCTrackEvent event) {
        prevOnTrack?.call(event);
        if (event.streams.isNotEmpty) {
          remoteRenderer.srcObject = event.streams.first;
          Helper.setSpeakerphoneOn(isSpeakerOn);
          notifyListeners();
        } else if (event.track.kind == 'video') {
          _attachRemoteVideoTrack(event.track);
        }
      };
    }
    try {
      final receivers = await pc.getReceivers();
      for (final r in receivers) {
        final t = r.track;
        if (t != null && t.kind == 'video') {
          await _attachRemoteVideoTrack(t);
        }
      }
    } catch (_) {}
  }

  /// Llama al frente de calle KD9203 (Extensión 8000) para monitorear cámara en vivo
  Future<void> monitorDoorCamera() async {
    if (config == null) return;
    if (!isRegistered) {
      await connectSip();
    }
    _currentCallIsOutgoing = true;
    _currentCallWasAnswered = false;
    isMicMuted = false;
    isSpeakerOn = true;

    await _recordEvent(
      AccessEventType.cameraMonitor,
      'Monitoreo de cámara iniciado',
      'Frente de calle KD9203 (Ext. ${config!.doorExten})',
    );

    try {
      final stream = await _acquireAudioOnlyStream();
      final callOptions = _prepareVideoCallOptions(isAnswer: false);
      if (stream == null) {
        callOptions['mediaConstraints'] = <String, dynamic>{
          'audio': false,
          'video': false,
        };
      }
      final ok = await _helper.call(
        'sip:${config!.doorExten}@${config!.sipHost}',
        voiceOnly: false,
        mediaStream: stream,
        customOptions: callOptions,
      );
      if (!ok) {
        lastErrorMessage =
            'SIP aún no conectado al servidor (${config!.wsUrl})';
        notifyListeners();
      }
    } catch (e) {
      lastErrorMessage = 'Error iniciando llamada: $e';
      notifyListeners();
    }
  }

  /// Atiende la llamada entrante del portero KD9203 con audio y video H.264
  Future<void> answerIncomingCall() async {
    if (activeCall == null) return;
    _currentCallWasAnswered = true;
    HapticFeedback.mediumImpact();

    try {
      final stream = await _acquireAudioOnlyStream();
      final answerOptions = _prepareVideoCallOptions(isAnswer: true);
      if (stream == null) {
        answerOptions['mediaConstraints'] = <String, dynamic>{
          'audio': false,
          'video': false,
        };
      }
      activeCall!.answer(
        answerOptions,
        mediaStream: stream,
      );
      await Helper.setSpeakerphoneOn(true);
      isSpeakerOn = true;
      await _bindCallPeerConnection(activeCall!);
      notifyListeners();
    } catch (e) {
      lastErrorMessage = 'Error atendiendo llamada: $e';
      notifyListeners();
    }
  }

  /// Envía el pulso DTMF '#' (o código secundario) para accionar el relé del KD9203
  Future<void> unlockDoor({String? customCode}) async {
    if (activeCall == null || config == null) return;
    final code = customCode ?? config!.dtmfUnlock;
    HapticFeedback.heavyImpact();
    activeCall!.sendDTMF(code);

    lastUnlockedCode = code;
    isDoorUnlockedFeedback = true;
    notifyListeners();

    await _recordEvent(
      AccessEventType.doorUnlocked,
      'Puerta Principal Destrabada ($code)',
      'Apertura remota enviada al frente KD9203',
    );

    Future.delayed(const Duration(seconds: 3), () {
      isDoorUnlockedFeedback = false;
      notifyListeners();
    });
  }

  void toggleMute() {
    if (activeCall == null) return;
    HapticFeedback.selectionClick();
    isMicMuted = !isMicMuted;
    if (isMicMuted) {
      activeCall!.mute(true, false);
    } else {
      activeCall!.unmute(true, false);
    }
    notifyListeners();
  }

  Future<void> toggleSpeaker() async {
    HapticFeedback.selectionClick();
    isSpeakerOn = !isSpeakerOn;
    await Helper.setSpeakerphoneOn(isSpeakerOn);
    notifyListeners();
  }

  void hangup() {
    HapticFeedback.lightImpact();
    activeCall?.hangup();
  }

  void _startCallTimer() {
    _callTimer?.cancel();
    callDurationSeconds = 0;
    _callTimer = Timer.periodic(const Duration(seconds: 1), (_) {
      callDurationSeconds++;
      notifyListeners();
    });
  }

  void _stopCallTimer() {
    _callTimer?.cancel();
    _callTimer = null;
  }

  // === Eventos de SIPUAHelper ===

  @override
  void registrationStateChanged(RegistrationState state) {
    registrationState = state.state ?? RegistrationStateEnum.NONE;
    if (registrationState == RegistrationStateEnum.REGISTRATION_FAILED) {
      lastErrorMessage =
          'Fallo de autenticación SIP (${state.cause ?? "ver clave"})';
    } else if (registrationState == RegistrationStateEnum.REGISTERED) {
      lastErrorMessage = null;
    }
    notifyListeners();
  }

  @override
  void callStateChanged(Call call, CallState state) {
    activeCall = call;
    callState = state.state;

    if (state.state == CallStateEnum.CALL_INITIATION ||
        state.state == CallStateEnum.CONNECTING ||
        state.state == CallStateEnum.PROGRESS ||
        state.state == CallStateEnum.ACCEPTED ||
        state.state == CallStateEnum.CONFIRMED) {
      _bindCallPeerConnection(call);
    }

    if (state.state == CallStateEnum.PROGRESS &&
        call.direction == Direction.incoming) {
      _currentCallIsOutgoing = false;
      _currentCallWasAnswered = false;
      HapticFeedback.vibrate();
    } else if (state.state == CallStateEnum.CONFIRMED) {
      _currentCallWasAnswered = true;
      _startCallTimer();
      Helper.setSpeakerphoneOn(isSpeakerOn);
      if (!_currentCallIsOutgoing) {
        _recordEvent(
          AccessEventType.ringAnswered,
          'Timbre atendido (Depto ${config?.exten ?? ""})',
          'Comunicación H.264 establecida',
        );
      }
    } else if (state.state == CallStateEnum.STREAM && state.stream != null) {
      if (state.originator == Originator.remote) {
        if (state.stream!.getVideoTracks().isNotEmpty ||
            remoteRenderer.srcObject == null) {
          remoteRenderer.srcObject = state.stream;
        }
        Helper.setSpeakerphoneOn(isSpeakerOn);
      }
    } else if (state.state == CallStateEnum.ENDED ||
        state.state == CallStateEnum.FAILED) {
      if (state.state == CallStateEnum.FAILED) {
        lastErrorMessage = 'Llamada fallida (${state.cause ?? "sin detalle"})';
      }
      if (!_currentCallIsOutgoing && !_currentCallWasAnswered) {
        _recordEvent(
          AccessEventType.ringMissed,
          'Timbre perdido',
          'Llamada entrante del frente de calle no atendida',
        );
      }
      _stopCallTimer();
      callDurationSeconds = 0;
      remoteRenderer.srcObject = null;
      _syntheticRemoteStream = null;
      _boundPc = null;
      activeCall = null;
    }
    notifyListeners();
  }

  @override
  void transportStateChanged(TransportState state) {
    transportState = state.state;
    if (state.state == TransportStateEnum.DISCONNECTED && config != null) {
      if (!isRegistered && state.cause != null) {
        lastErrorMessage = 'WSS desconectado (${state.cause})';
      }
      _reconnectTimer?.cancel();
      _reconnectTimer = Timer(const Duration(seconds: 5), () {
        if (!isRegistered) connectSip();
      });
    }
    notifyListeners();
  }

  @override
  void onNewMessage(SIPMessageRequest msg) {}

  @override
  void onNewNotify(Notify ntf) {}

  @override
  void onNewReinvite(ReInvite event) {}

  @override
  void dispose() {
    _callTimer?.cancel();
    _reconnectTimer?.cancel();
    _helper.removeSipUaHelperListener(this);
    remoteRenderer.dispose();
    super.dispose();
  }
}
