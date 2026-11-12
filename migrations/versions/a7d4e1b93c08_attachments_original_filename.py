"""attachments 加 original_filename（上传时那个名字）

「附件命名模板」改了之后要能**对已有附件重整一遍**（用户 2026-10-27：「我们
需要在模板那个地方加一个更新的按钮,如果我选择了新模板,要对所有已经存在的文件
进行改名」）。重整要从**原始文件名**重算，不能从当前名字重算：

  - 后缀必须取自原名。从当前名字取的话，第一次重整之后 `a.pdf` 变成
    `Smith_2020_标题.pdf`，第二次重整再从它取后缀还对；可一旦某条模板渲染出
    空串（占位全取不到值）而退回原名，两种来源就开始分叉。
  - 更要紧的是**可回退**。改名只动这一列文字（字节按 digest 存，不动），所以
    存下原名就意味着"模板选错了"是可撤销的；不存就不是，而按 §10.4 不可撤销的
    操作要拦一道确认、还得让用户接受它不可逆。用户选了"存下来"。

★ 回填属于「算得出来，而且要算」那一类（见 `371261a06aaf` 里那张四种形状的
表）：这一列对老数据的正确答案就是**当前的 `filename`**——到这条迁移为止还没有
任何代码改过附件名字，所以现在库里存的那个就是上传时那个。写
`UPDATE attachments SET original_filename = filename` 一句就完了，不是常量所以
`server_default` 顶不了这个班。

`server_default=''` 仍然要给：这张表已经有行，而这一列 NOT NULL，不给的话这条
ALTER 直接失败。回填紧接着把空串全部盖掉。**新插入的行不靠这个默认值**——
`domain.attachments.create_attachment` 把它作为必填参数收，`features.uploading`
那边传的是用户上传时的原始文件名（不是模板渲染后那个）。

Revision ID: a7d4e1b93c08
Revises: 371261a06aaf
Create Date: 2026-10-27 10:30:00.000000
"""
from alembic import op
import sqlalchemy as sa


revision = 'a7d4e1b93c08'
down_revision = '371261a06aaf'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'attachments',
        sa.Column('original_filename', sa.String(length=512), server_default='', nullable=False),
    )
    _backfill()


def _backfill() -> None:
    """老数据的原名 = 现在的 filename（到此为止没有任何代码改过附件名）。"""
    bind = op.get_bind()
    result = bind.execute(
        sa.text("UPDATE attachments SET original_filename = filename WHERE original_filename = ''")
    )
    print(f"original_filename 回填：{result.rowcount} 行")


def downgrade() -> None:
    # 降级有损：丢掉的是「这个附件上传时叫什么」。已经按模板重整过名字的附件，
    # 降级之后就再也回不到原名了——所以真要降级，先确认不需要回退重整。
    op.drop_column('attachments', 'original_filename')
