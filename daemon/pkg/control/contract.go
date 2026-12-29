package control

import (
	"bufio"
	"bytes"
	"encoding/json"
	"fmt"
	"math"
	"sort"
	"strconv"
	"strings"
)

// ContractError uses a stable cross-language error code as its message.
type ContractError struct {
	Code    string
	Message string
}

func (e *ContractError) Error() string { return e.Code }

func contractFail(code string) error { return &ContractError{Code: code} }

type FramePlan struct {
	Seq      int                       `json:"seq"`
	OffsetNS int64                     `json:"offset_ns"`
	EventID  *string                   `json:"event_id"`
	Puts     map[string]map[string]any `json:"puts"`
}

type normalizedLink struct {
	logicalID  string
	generation int64
	endpoints  []string
	initial    []map[string]any
}

type scenarioInfo struct {
	scenarioID string
	order      []string
	links      map[string]*normalizedLink
}

type bindingInstance struct {
	instanceID string
	nodeIndex  int64
}

type bindingLink struct {
	linkID     string
	generation int64
}

type bindingInfo struct {
	scenarioID string
	instances  map[string]bindingInstance
	links      map[string]bindingLink
}

// DecodeJSON decodes JSON preserving integers as json.Number.
func DecodeJSON(data []byte) (any, error) {
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.UseNumber()
	var out any
	if err := dec.Decode(&out); err != nil {
		return nil, err
	}
	return out, nil
}

func LoadTraceJSONL(data []byte) ([]any, error) {
	var frames []any
	scanner := bufio.NewScanner(bytes.NewReader(data))
	buf := make([]byte, 0, 64*1024)
	scanner.Buffer(buf, 8*1024*1024)
	lineNo := 0
	for scanner.Scan() {
		lineNo++
		line := strings.TrimSpace(scanner.Text())
		if line == "" {
			continue
		}
		obj, err := DecodeJSON([]byte(line))
		if err != nil {
			return nil, contractFail("InvalidField")
		}
		frames = append(frames, obj)
	}
	if err := scanner.Err(); err != nil {
		return nil, err
	}
	return frames, nil
}

func asObject(v any) (map[string]any, bool) {
	m, ok := v.(map[string]any)
	return m, ok
}

func asArray(v any) ([]any, bool) {
	a, ok := v.([]any)
	return a, ok
}

func asString(v any) (string, bool) {
	s, ok := v.(string)
	return s, ok
}

func asBool(v any) (bool, bool) {
	b, ok := v.(bool)
	return b, ok
}

func asInt(v any) (int64, bool) {
	switch x := v.(type) {
	case json.Number:
		i, err := strconv.ParseInt(string(x), 10, 64)
		if err != nil {
			return 0, false
		}
		return i, true
	case int:
		return int64(x), true
	case int32:
		return int64(x), true
	case int64:
		return x, true
	case float64:
		if math.Trunc(x) == x && !math.IsInf(x, 0) {
			return int64(x), true
		}
		return 0, false
	default:
		return 0, false
	}
}

func normalizeInitialRow(v any) (map[string]any, error) {
	row, ok := asObject(v)
	if !ok {
		return nil, contractFail("InvalidField")
	}
	for _, name := range []string{"connect", "delay_us", "loss_1e4", "rate_Bps"} {
		if _, ok := row[name]; !ok {
			return nil, contractFail("InvalidField")
		}
	}
	out := map[string]any{}
	if b, ok := asBool(row["connect"]); ok {
		out["connect"] = b
	} else if i, ok := asInt(row["connect"]); ok && (i == 0 || i == 1) {
		out["connect"] = i == 1
	} else {
		return nil, contractFail("InvalidField")
	}
	for _, name := range []string{"delay_us", "loss_1e4", "rate_Bps"} {
		i, ok := asInt(row[name])
		if !ok || i < 0 || (name == "loss_1e4" && i > 10000) {
			return nil, contractFail("BadUnit")
		}
		out[name] = i
	}
	return out, nil
}

func parseScenario(raw any) (*scenarioInfo, error) {
	m, ok := asObject(raw)
	if !ok {
		return nil, contractFail("InvalidField")
	}
	scenarioID, ok := asString(m["scenario_id"])
	if !ok || scenarioID == "" {
		return nil, contractFail("InvalidField")
	}
	var linksRaw []map[string]any
	if linkVal, exists := m["link"]; exists && linkVal != nil {
		item, ok := asObject(linkVal)
		if !ok {
			return nil, contractFail("InvalidField")
		}
		linksRaw = append(linksRaw, item)
	} else if linksVal, ok := m["links"]; ok && linksVal != nil {
		if arr, ok := asArray(linksVal); ok {
			for _, item := range arr {
				obj, ok := asObject(item)
				if !ok {
					return nil, contractFail("InvalidField")
				}
				linksRaw = append(linksRaw, obj)
			}
		} else if obj, ok := asObject(linksVal); ok {
			keys := sortedKeys(obj)
			for _, logical := range keys {
				item, ok := asObject(obj[logical])
				if !ok {
					return nil, contractFail("InvalidField")
				}
				merged := map[string]any{}
				for k, v := range item {
					merged[k] = v
				}
				if _, exists := merged["logical_id"]; !exists {
					merged["logical_id"] = logical
				}
				linksRaw = append(linksRaw, merged)
			}
		} else {
			return nil, contractFail("InvalidField")
		}
	}
	if len(linksRaw) == 0 {
		return nil, contractFail("InvalidField")
	}
	info := &scenarioInfo{scenarioID: scenarioID, links: map[string]*normalizedLink{}}
	for _, item := range linksRaw {
		logicalID, ok := asString(item["logical_id"])
		if !ok || logicalID == "" {
			return nil, contractFail("InvalidField")
		}
		if _, exists := info.links[logicalID]; exists {
			return nil, contractFail("InvalidField")
		}
		generation, ok := asInt(item["generation"])
		if !ok || generation < 0 {
			return nil, contractFail("InvalidField")
		}
		endpointsArr, ok := asArray(item["endpoints"])
		if !ok || len(endpointsArr) != 2 {
			return nil, contractFail("InvalidField")
		}
		endpoints := make([]string, 2)
		for i, e := range endpointsArr {
			s, ok := asString(e)
			if !ok || s == "" {
				return nil, contractFail("InvalidField")
			}
			endpoints[i] = s
		}
		if endpoints[0] == endpoints[1] {
			return nil, contractFail("InvalidField")
		}
		initialArr, ok := asArray(item["initial"])
		if !ok || len(initialArr) != 2 {
			return nil, contractFail("InvalidField")
		}
		initial := make([]map[string]any, 2)
		for i, row := range initialArr {
			norm, err := normalizeInitialRow(row)
			if err != nil {
				return nil, err
			}
			initial[i] = norm
		}
		info.links[logicalID] = &normalizedLink{
			logicalID: logicalID, generation: generation, endpoints: endpoints, initial: initial,
		}
		info.order = append(info.order, logicalID)
	}
	return info, nil
}

func parseBinding(raw any, scenario *scenarioInfo) (*bindingInfo, error) {
	m, ok := asObject(raw)
	if !ok {
		return nil, contractFail("InvalidField")
	}
	if sid, ok := asString(m["scenario_id"]); !ok || sid != scenario.scenarioID {
		return nil, contractFail("BindingMismatch")
	}
	rawInstances, ok := asObject(m["instances"])
	if !ok {
		return nil, contractFail("InvalidField")
	}
	out := &bindingInfo{
		scenarioID: scenario.scenarioID,
		instances:  map[string]bindingInstance{},
		links:      map[string]bindingLink{},
	}
	for logical, v := range rawInstances {
		info, ok := asObject(v)
		if !ok {
			return nil, contractFail("InvalidField")
		}
		instID, ok := asString(info["instance_id"])
		if !ok || instID == "" {
			return nil, contractFail("InvalidField")
		}
		nodeIndex, ok := asInt(info["node_index"])
		if !ok || nodeIndex < 0 {
			return nil, contractFail("InvalidField")
		}
		out.instances[logical] = bindingInstance{instanceID: instID, nodeIndex: nodeIndex}
	}
	rawLinks, ok := asObject(m["links"])
	if !ok {
		return nil, contractFail("InvalidField")
	}
	physicalKeys := map[string]string{}
	for _, logical := range scenario.order {
		link := scenario.links[logical]
		infoVal, exists := rawLinks[logical]
		info, ok := asObject(infoVal)
		if !exists || !ok {
			return nil, contractFail("UnknownID")
		}
		linkID, ok := asString(info["link_id"])
		if !ok || linkID == "" {
			return nil, contractFail("InvalidField")
		}
		generation, ok := asInt(info["generation"])
		if !ok || generation != link.generation {
			return nil, contractFail("StaleGeneration")
		}
		seenNodes := map[int64]bool{}
		for _, ep := range link.endpoints {
			inst, exists := out.instances[ep]
			if !exists {
				return nil, contractFail("UnknownID")
			}
			if seenNodes[inst.nodeIndex] {
				return nil, contractFail("UnsupportedSide")
			}
			seenNodes[inst.nodeIndex] = true
			physicalKey := fmt.Sprintf("/node_%d/link_parameter/%s", inst.nodeIndex, linkID)
			if prev, dup := physicalKeys[physicalKey]; dup {
				_ = prev
				return nil, contractFail("FieldConflict")
			}
			physicalKeys[physicalKey] = logical + "/" + ep
		}
		out.links[logical] = bindingLink{linkID: linkID, generation: generation}
	}
	return out, nil
}

func sortedKeys(m map[string]any) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}

func rowEqual(a, b map[string]any) bool {
	if len(a) != len(b) {
		return false
	}
	for k, v := range a {
		if bv, ok := b[k]; !ok || bv != v {
			return false
		}
	}
	return true
}

func copyRow(row map[string]any) map[string]any {
	out := map[string]any{}
	for k, v := range row {
		out[k] = v
	}
	return out
}

func convertRow(row map[string]any) map[string]any {
	connect := int64(0)
	if b, ok := row["connect"].(bool); ok && b {
		connect = 1
	}
	return map[string]any{
		"delay":     row["delay_us"],
		"bandwidth": row["rate_Bps"],
		"loss":      row["loss_1e4"],
		"connect":   connect,
	}
}

type traceValidator struct {
	scenario     *scenarioInfo
	binding      *bindingInfo
	tables       map[string][]map[string]any
	physicalKeys map[string][2]string
	positions    map[string]map[string]any
	previousTime int64
	expectedSeq  int
	seenEvents   map[string]bool
}

func newTraceValidator(scenario *scenarioInfo, binding *bindingInfo) *traceValidator {
	tables := map[string][]map[string]any{}
	physicalKeys := map[string][2]string{}
	for _, logical := range scenario.order {
		link := scenario.links[logical]
		rows := make([]map[string]any, 2)
		rows[0] = copyRow(link.initial[0])
		rows[1] = copyRow(link.initial[1])
		tables[logical] = rows
		var keys [2]string
		bound := binding.links[logical]
		for side, endpoint := range link.endpoints {
			inst := binding.instances[endpoint]
			keys[side] = fmt.Sprintf("/node_%d/link_parameter/%s", inst.nodeIndex, bound.linkID)
		}
		physicalKeys[logical] = keys
	}
	return &traceValidator{
		scenario: scenario, binding: binding, tables: tables, physicalKeys: physicalKeys,
		positions: map[string]map[string]any{}, previousTime: -1,
		expectedSeq: 1, seenEvents: map[string]bool{},
	}
}

func (v *traceValidator) targetLink(obj map[string]any) (*normalizedLink, error) {
	logicalVal, ok := asString(obj["id"])
	if !ok {
		return nil, contractFail("UnknownID")
	}
	link, exists := v.scenario.links[logicalVal]
	if !exists {
		return nil, contractFail("UnknownID")
	}
	generation, ok := asInt(obj["generation"])
	if !ok || generation != link.generation {
		return nil, contractFail("StaleGeneration")
	}
	return link, nil
}

type frameCandidate struct {
	plan          *FramePlan
	affected      map[string][]map[string]any
	affectedOrder []string
	positions     map[string]map[string]any
	eventID       *string
	previousTime  int64
	nextSeq       int
}

func (v *traceValidator) preview(frameVal any) (*frameCandidate, error) {
	frame, ok := asObject(frameVal)
	if !ok {
		return nil, contractFail("InvalidField")
	}
	seq, ok := asInt(frame["seq"])
	if !ok || seq != int64(v.expectedSeq) {
		return nil, contractFail("SequenceGap")
	}
	offset, ok := asInt(frame["offset_ns"])
	if !ok || offset < 0 || offset < v.previousTime {
		return nil, contractFail("TimeOrder")
	}
	var state []any
	if rawState, exists := frame["state"]; exists && rawState != nil {
		arr, ok := asArray(rawState)
		if !ok {
			return nil, contractFail("InvalidField")
		}
		state = arr
	}
	eventVal, hasEvent := frame["event"]
	var event map[string]any
	eventTruthy := false
	if hasEvent && eventVal != nil {
		evObj, ok := asObject(eventVal)
		if !ok {
			return nil, contractFail("InvalidField")
		}
		if len(evObj) > 0 {
			event = evObj
			eventTruthy = true
		}
	}
	if eventTruthy && len(state) > 0 {
		return nil, contractFail("EventMustBeSeparate")
	}

	affected := map[string][]map[string]any{}
	affectedOrder := make([]string, 0)
	ensureLink := func(logical string) []map[string]any {
		if rows, exists := affected[logical]; exists {
			return rows
		}
		baseRows := v.tables[logical]
		rows := []map[string]any{copyRow(baseRows[0]), copyRow(baseRows[1])}
		affected[logical] = rows
		affectedOrder = append(affectedOrder, logical)
		return rows
	}
	newPositions := map[string]map[string]any{}
	puts := map[string]map[string]any{}
	touched := map[string]bool{}
	for _, itemVal := range state {
		item, ok := asObject(itemVal)
		if !ok {
			return nil, contractFail("InvalidField")
		}
		kind, _ := asString(item["kind"])
		if kind == "position" {
			logical, ok := asString(item["id"])
			if !ok {
				return nil, contractFail("UnknownID")
			}
			inst, exists := v.binding.instances[logical]
			if !exists {
				return nil, contractFail("UnknownID")
			}
			key := "/position/" + inst.instanceID
			if touched[key] {
				return nil, contractFail("FieldConflict")
			}
			touched[key] = true
			lat, ok1 := asInt(item["lat_nrad"])
			lon, ok2 := asInt(item["lon_nrad"])
			alt, ok3 := asInt(item["alt_mm"])
			latF := float64(math.Pi) / 2 * 1e9
			lonF := float64(math.Pi) * 1e9
			latLimit := int64(latF) + 1
			lonLimit := int64(lonF) + 1
			if !ok1 || !ok2 || !ok3 || lat < -latLimit || lat > latLimit || lon < -lonLimit || lon > lonLimit {
				return nil, contractFail("BadUnit")
			}
			value := map[string]any{
				"latitude":  float64(lat) / 1e9,
				"longitude": float64(lon) / 1e9,
				"altitude":  float64(alt) / 1e3,
			}
			current, existsNow := newPositions[key]
			if !existsNow {
				current, existsNow = v.positions[key]
			}
			if !existsNow || !rowEqual(current, value) {
				newPositions[key] = value
				puts[key] = value
			}
			continue
		}
		if kind != "link" {
			return nil, contractFail("UnsupportedKind")
		}
		link, err := v.targetLink(item)
		if err != nil {
			return nil, err
		}
		side, ok := asInt(item["side"])
		if !ok || (side != 0 && side != 1) {
			return nil, contractFail("InvalidSide")
		}
		patchVal, exists := item["set"]
		patch, ok := asObject(patchVal)
		if !exists || !ok {
			return nil, contractFail("InvalidField")
		}
		rows := ensureLink(link.logicalID)
		for _, name := range sortedKeys(patch) {
			if name != "delay_us" && name != "loss_1e4" && name != "rate_Bps" {
				return nil, contractFail("InvalidField")
			}
			marker := fmt.Sprintf("%s|%d|%s", link.logicalID, side, name)
			if touched[marker] {
				return nil, contractFail("FieldConflict")
			}
			touched[marker] = true
			value, ok := asInt(patch[name])
			if !ok || value < 0 || (name == "loss_1e4" && value > 10000) {
				return nil, contractFail("BadUnit")
			}
			rows[side][name] = value
		}
	}
	var eventID *string
	if eventTruthy {
		link, err := v.targetLink(event)
		if err != nil {
			return nil, err
		}
		if kindVal, _ := asString(event["kind"]); kindVal != "link.connectivity" {
			return nil, contractFail("UnsupportedEvent")
		}
		rawEventID, ok := asString(event["event_id"])
		if !ok || rawEventID == "" {
			return nil, contractFail("InvalidField")
		}
		if v.seenEvents[rawEventID] {
			return nil, contractFail("DuplicateEvent")
		}
		connect, ok := asBool(event["connect"])
		if !ok {
			return nil, contractFail("InvalidField")
		}
		rows := ensureLink(link.logicalID)
		for _, row := range rows {
			row["connect"] = connect
		}
		idCopy := rawEventID
		eventID = &idCopy
	}
	for _, logical := range affectedOrder {
		rows := affected[logical]
		baseRows := v.tables[logical]
		for side := 0; side < 2; side++ {
			if rowEqual(rows[side], baseRows[side]) {
				continue
			}
			puts[v.physicalKeys[logical][side]] = convertRow(rows[side])
		}
	}
	return &frameCandidate{
		plan: &FramePlan{Seq: int(seq), OffsetNS: offset, EventID: eventID, Puts: puts},
		affected: affected, affectedOrder: affectedOrder, positions: newPositions,
		eventID: eventID, previousTime: offset, nextSeq: v.expectedSeq + 1,
	}, nil
}

func (v *traceValidator) commitCandidate(c *frameCandidate) {
	for logical, rows := range c.affected {
		v.tables[logical] = []map[string]any{copyRow(rows[0]), copyRow(rows[1])}
	}
	for key, val := range c.positions {
		v.positions[key] = val
	}
	if c.eventID != nil {
		v.seenEvents[*c.eventID] = true
	}
	v.previousTime = c.previousTime
	v.expectedSeq = c.nextSeq
}

func (v *traceValidator) apply(frameVal any) (*FramePlan, error) {
	candidate, err := v.preview(frameVal)
	if err != nil {
		return nil, err
	}
	v.commitCandidate(candidate)
	return candidate.plan, nil
}

// PlanTrace validates the contract and returns per-frame physical write sets.
func PlanTrace(scenarioRaw, bindingRaw any, frames []any) ([]FramePlan, error) {
	scenario, err := parseScenario(scenarioRaw)
	if err != nil {
		return nil, err
	}
	binding, err := parseBinding(bindingRaw, scenario)
	if err != nil {
		return nil, err
	}
	validator := newTraceValidator(scenario, binding)
	out := make([]FramePlan, 0, len(frames))
	for _, frame := range frames {
		plan, err := validator.apply(frame)
		if err != nil {
			return nil, err
		}
		out = append(out, *plan)
	}
	return out, nil
}
