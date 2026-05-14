export PYTHONPATH=$PYTHONPATH:.
export API_KEY="sk-fb8d374819dd4a8b91d0446d7390f9d0"
export API_BASE_URL="https://dashscope.aliyuncs.com/compatible-mode/v1"


python gui_rewalk/run_random_walker.py \
    --task_num 10 \
    --vm_provider "vmware" \
    --path_to_vm  "C:\Users\Admin\Desktop\GUI agent\GUI-ReWalk\OSWorld\vmware_vm_data\Ubuntu0\Ubuntu0.vmx" \
    --observation_type screenshot \
    --action_space gen_data \
    --model qwen \
    --model_version qwen3-vl-plus\
    --exce_task_completion True \
    --reverse_inference True \
    --summary_inference True \
    --max_random_actions 2 \
    --max_guided_actions 2 \
    --random_walk_cross_app 1 \
    --max_guided_actions_after_openapp 3 \
    --max_trajectory_length 1 \
    --score_threshold 2 \
    --pq_format qwen_train_multi_steps \
    --ocr_model_path OmniParser\weights\icon_detect\model.pt \
    --random_walker True \
    --enable_thinking True \
    --use_ark True \
    --result_dir result

$env:PYTHONPATH = "$env:PYTHONPATH;."
$env:API_KEY = "91dceba0-68b7-4575-b78f-25a52b823171"
$env:API_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"

    python gui_rewalk/run_random_walker.py `
    --task_num 100 `
    --vm_provider "vmware" `
    --path_to_vm "C:\Users\Admin\Desktop\GUI agent\GUI-ReWalk\OSWorld\vmware_vm_data\Ubuntu0\Ubuntu0.vmx" `
    --observation_type screenshot `
    --action_space gen_data `
    --model Doubao `
    --model_version doubao-seed-1-8-251228 `
    --exce_task_completion  `
    --reverse_inference  `
    --summary_inference  `
    --max_random_actions 2 `
    --max_guided_actions 2 `
    --random_walk_cross_app 1 `
    --max_guided_actions_after_openapp 3 `
    --max_trajectory_length 1 `
    --score_threshold 2 `
    --pq_format qwen_train_multi_steps `
    --ocr_model_path "OmniParser/weights/icon_detect/model.pt" `
    --random_walker  `
    --enable_thinking  `
    --use_ark  `
    --result_dir result
    --dfs_only_debg

    python gui_rewalk/run_random_walker.py --path_to_vm "OSWorld/vmware_vm_data/Ubuntu0/Ubuntu0.vmx" --vm_provider vmware --task_num 1 --action_space gen_data --result_dir result --model Doubao --model_version doubao-seed-1-8-251228 --ocr_model_path "OmniParser/weights/icon_detect/model.pt" --exploration_mode graph --max_graph_states 5 --max_graph_actions 10 --app_name setting --save_node_artifacts --use_ark --dfs_only_debug --resume_graph
    