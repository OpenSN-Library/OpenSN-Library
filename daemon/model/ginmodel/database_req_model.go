package ginmodel

type DeleteDatabaseItemRequest struct {
	Key         string `json:"key"`
	ModRevision int64  `json:"mod_revision,omitempty"`
}

type UpdateDatabaseItemRequest struct {
	Key         string `json:"key"`
	Val         string `json:"item"`
	ModRevision int64  `json:"mod_revision,omitempty"`
}
