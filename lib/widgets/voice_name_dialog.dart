import 'package:flutter/material.dart';

import '../app_theme.dart';

Future<String?> showVoiceNameDialog(
  BuildContext context, {
  String initialName = '',
  String title = '목소리 이름 정하기',
}) {
  return showDialog<String>(
    context: context,
    builder: (_) => _VoiceNameDialog(initialName: initialName, title: title),
  );
}

class _VoiceNameDialog extends StatefulWidget {
  const _VoiceNameDialog({required this.initialName, required this.title});
  final String initialName;
  final String title;

  @override
  State<_VoiceNameDialog> createState() => _VoiceNameDialogState();
}

class _VoiceNameDialogState extends State<_VoiceNameDialog> {
  late final TextEditingController _controller;
  String? _error;

  @override
  void initState() {
    super.initState();
    _controller = TextEditingController(text: widget.initialName);
  }

  @override
  void dispose() {
    _controller.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return AlertDialog(
      backgroundColor: AppColors.pageSurface,
      title: Text(widget.title, style: const TextStyle(color: Colors.white)),
      content: TextField(
        controller: _controller,
        autofocus: true,
        maxLength: 50,
        style: const TextStyle(color: Colors.white),
        decoration: InputDecoration(
          labelText: '목소리 이름',
          hintText: '예: 엄마의 목소리',
          errorText: _error,
        ),
      ),
      actions: [
        TextButton(
          onPressed: () => Navigator.pop(context),
          child: const Text('취소'),
        ),
        FilledButton(
          onPressed: () {
            final name = _controller.text.trim();
            if (name.isEmpty) {
              setState(() => _error = '이름을 입력해 주세요.');
              return;
            }
            Navigator.pop(context, name);
          },
          child: const Text('저장'),
        ),
      ],
    );
  }
}
