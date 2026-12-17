// Package items 是"四档状态机"的唯一实现。
//
// 只有四个状态、六种动作；**没有编辑、没有删除**——动作只改变 state，
// 谁在什么时候改的由 decision 表留痕（append-only）。
package items

import "errors"

// State 是知识条目的四档状态。
type State string

const (
	// Pending 待确认：挖出来/导进来，等人判断（不下发给机器、不进 prompt）。
	Pending State = "pending"
	// Private 已确认·私有：进了个人知识库，本机 agent 会用。
	Private State = "private"
	// Shared 已确认·共享：个人知识库里，同时共享给团队（KS 有副本）。
	Shared State = "shared"
	// Rejected 不入库：判断过、不要；历史留着，允许改判。
	Rejected State = "rejected"
)

// Action 是标记动作。
type Action string

const (
	// ConfirmPrivate 确认入库（不共享）。
	ConfirmPrivate Action = "confirm_private"
	// ConfirmShared 确认入库并共享。
	ConfirmShared Action = "confirm_shared"
	// Reject 不入库。
	Reject Action = "reject"
	// Unshare 撤回共享（仍留在个人知识库）。
	Unshare Action = "unshare"
	// Forget 忘掉（等价于标记不入库；共享中的会同时撤回 KS）。
	Forget Action = "forget"
)

var (
	// ErrInvalidTransition 表示这个状态下不允许这个动作（HTTP 409）。
	ErrInvalidTransition = errors.New("invalid transition")
	// ErrUnknownAction 表示动作名不认识（HTTP 400）。
	ErrUnknownAction = errors.New("unknown action")
)

var actions = map[string]Action{
	string(ConfirmPrivate): ConfirmPrivate,
	string(ConfirmShared):  ConfirmShared,
	string(Reject):         Reject,
	string(Unshare):        Unshare,
	string(Forget):         Forget,
}

// ParseAction 把请求里的字符串转成动作；不认识就报错（不要静默当成某一种）。
func ParseAction(raw string) (Action, error) {
	action, ok := actions[raw]
	if !ok {
		return "", ErrUnknownAction
	}
	return action, nil
}

// Apply 计算下一个状态；不允许的迁移返回 ErrInvalidTransition。
//
// 允许的迁移（与 spec §6.2 一一对应）：
//
//	pending  --confirm_private--> private
//	pending  --confirm_shared--> shared
//	pending  --reject/forget---> rejected
//	private  --confirm_shared--> shared
//	private  --reject/forget---> rejected
//	shared   --unshare--------> private
//	shared   --reject/forget---> rejected
//	rejected --confirm_private--> private
//	rejected --confirm_shared--> shared
func Apply(current State, action Action) (State, error) {
	switch action {
	case ConfirmPrivate:
		if current == Pending || current == Rejected {
			return Private, nil
		}
	case ConfirmShared:
		if current == Pending || current == Rejected || current == Private {
			return Shared, nil
		}
	case Reject, Forget:
		if current == Pending || current == Private || current == Shared {
			return Rejected, nil
		}
	case Unshare:
		if current == Shared {
			return Private, nil
		}
	default:
		return "", ErrUnknownAction
	}
	return "", ErrInvalidTransition
}

// IsTerminalToKS 判断这个动作是否要动 KS（共享/撤回）。
func (a Action) IsTerminalToKS() bool { return a == ConfirmShared || a == Unshare }
