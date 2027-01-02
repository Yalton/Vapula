package scheduler

// Finish is how GitPipelineExecutor hands every end of a job to the scheduler,
// for tests outside the package (end_views_test.go).
var Finish = GitPipelineExecutor.finish
