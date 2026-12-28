"""The note that lists the files attached to this turn or to its thread's first message."""

from __future__ import annotations

from .sections import CompositionContext, PromptSection


class AttachmentSection(PromptSection):
    """Tells the engine what got attached to this turn.

    Attachments are downloaded and their local path lands on
    RequestContext.files; without this section the engine answers without
    knowing a file arrived at all.
    """

    def applies_to(self, ctx: CompositionContext) -> bool:
        return not ctx.request_header and self.has_content(ctx)

    @staticmethod
    def has_content(ctx: CompositionContext) -> bool:
        return bool(ctx.files) or ctx.missed_files > 0

    def render(self, ctx: CompositionContext) -> str:
        own = [f for f in ctx.files if not f.get("from_thread")]
        earlier = [f for f in ctx.files if f.get("from_thread")]
        lines = [""]
        if own or ctx.missed_files:
            lines += ["", "이 말에 파일이 붙어 있다."]
        heard = False
        others = False
        for f in own:
            lines.append(f"- {f.get('name')} ({f.get('mimetype')}) : {f.get('local_path')}")
            # Transcripts come from the attachment-saving step, not from here.
            if f.get("transcript"):
                lines.append(f"  - 받아쓴 말 : {f['transcript']}")
                heard = True
            elif f.get("transcript_error"):
                lines.append(f"  - 받아쓰기 실패 : {f['transcript_error']}")
                heard = True
            else:
                others = True
        if heard:
            lines.append(
                "음성 클립은 말을 건 사람이 소리로 한 말이다. "
                "받아쓴 말을 그 사람의 요청으로 보고 답한다. 음성 파일은 열지 않는다. "
                "답 첫 줄에 '> 들은 말 : <받아쓴 말>' 한 줄을 둔다. "
                "받아쓰기에 실패했으면 실패 사유를 그대로 적고 내용을 짐작하지 않는다."
            )
        if others:
            lines.append(
                "그 경로를 열어 내용을 직접 보고 답한다. 열어 보지 않고 이름만으로 짐작하지 않는다."
            )
        if earlier:
            lines += ["", "이 스레드 첫 글에 붙어 있던 파일이다."]
            for f in earlier:
                lines.append(f"- {f.get('name')} ({f.get('mimetype')}) : {f.get('local_path')}")
            lines.append(
                "첫 글이나 앞선 답의 내용을 묻거나 바로잡으라는 말이면 이 파일을 먼저 열어 본다. "
                "열어 보기 전에 앞선 답이 틀렸다고 정정하지 않는다."
            )
        if ctx.missed_files:
            lines.append(
                f"내려받지 못한 파일이 {ctx.missed_files}개 있다. "
                "그 파일 내용은 모르는 채로 답한다는 것을 밝힌다."
            )
        return "\n".join(lines)
