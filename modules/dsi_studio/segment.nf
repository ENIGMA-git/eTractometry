process SEGMENT_BUNDLES {

    label 'medium'
    label 'dsi_studio'

    tag "${subject}_${cfg.bundles.join('+')}"
    
    storeDir "${params.output_dir}/subjects/${subject}/tracts"

    input:
    tuple val(subject), path(model), path(mapping_mz), val(cfg)
    path atlas

    output:
    tuple val(subject), path("${cfg.bundles.size() > 1 ? '{' + cfg.bundles.join(',') + '}' : cfg.bundles[0]}/${subject}.*.tt.gz"),          optional: true, emit: tracts
    tuple val(subject), path("${cfg.bundles.size() > 1 ? '{' + cfg.bundles.join(',') + '}' : cfg.bundles[0]}/${subject}.*.tt.gz.stat.txt"), optional: true, emit: tract_stats
    tuple val(subject), path("${cfg.bundles.size() > 1 ? '{' + cfg.bundles.join(',') + '}' : cfg.bundles[0]}/debug/${subject}.*.nii.gz"), optional: true, emit: debug_rois
    tuple val(subject), path("${cfg.bundles.size() > 1 ? '{' + cfg.bundles.join(',') + '}' : cfg.bundles[0]}/${subject}.*.no_result.txt"), optional: true, emit: no_results
    path "${cfg.bundles.size() > 1 ? '{' + cfg.bundles.join(',') + '}' : cfg.bundles[0]}/${subject}_*.done",                                                emit: done


    script:
    def bundles      = cfg.bundles.join(',')
    def bundles_sh   = cfg.bundles.join(' ')
    def debug_value  = (cfg.debug ?: '0').toString()
    if (!(debug_value in ['0', '1'])) {
        throw new IllegalArgumentException("ATK debug must be 0 or 1 for ${bundles}; got '${debug_value}'")
    }
    def debug_arg = debug_value == '1' ? '--debug=1' : ''
    """
    export HOME="\${PWD}/.home"
    export XDG_DATA_HOME="\${PWD}/.xdg_data"
    export XDG_CACHE_HOME="\${PWD}/.xdg_cache"
    export XDG_CONFIG_HOME="\${PWD}/.xdg_config"
    mkdir -p "\${HOME}" "\${XDG_DATA_HOME}" "\${XDG_CACHE_HOME}" "\${XDG_CONFIG_HOME}"

    export LANG=C.UTF-8
    export LC_ALL=C.UTF-8

    echo "HOME=\${HOME}"
    echo "XDG_DATA_HOME=\${XDG_DATA_HOME}"
    
    # segment bundles for subject (group key: ${cfg.bundles[0]})
    dsi_studio --action=atk \\
        --thread_count=${task.cpus} \\
        --source="${model}" \\
        --output="./" \\
        --tractography_atlas="${atlas}/human.tt.gz" \\
        --track_id=${bundles} \\
        --template=${cfg.template} \\
        --otsu_threshold=${cfg.otsu_threshold} \\
        --fa_threshold=${cfg.fa_threshold} \\
        --turning_angle=${cfg.turning_angle} \\
        --smoothing=${cfg.smoothing} \\
        --step_size=${cfg.step_size} \\
        --tolerance=${cfg.tolerance} \\
        --track_voxel_ratio=${cfg.track_voxel_ratio} \\
        --tip_iteration=${cfg.tip_iteration} \\
        --check_ending=${cfg.check_ending} \\
        --use_roi=${cfg.use_roi} \\
        ${debug_arg} \\
        --overwrite=0

    # Store each bundle's outputs before marking segmentation complete.
    for b in ${bundles_sh}; do
        mkdir -p "\$b"
        prefix="${subject}.\${b}"
        for suffix in tt.gz tt.gz.stat.txt no_result.txt; do
            if [ -f "\${prefix}.\${suffix}" ]; then
                mv "\${prefix}.\${suffix}" "\$b/"
            fi
        done

        for region in seed limiting not_end roi roa; do
            debug_file="\${prefix}.\${region}.nii.gz"
            if [ -f "\$debug_file" ]; then
                mkdir -p "\$b/debug"
                mv "\$debug_file" "\$b/debug/"
            fi
        done

        if [ -f "\$b/\${prefix}.tt.gz" ] || [ -f "\$b/\${prefix}.no_result.txt" ]; then
            touch "\$b/${subject}_\${b}.done"
        else
            echo "Error: dsi_studio produced neither a tractogram nor a no-result file for ${subject}/\${b}" >&2
            exit 1
        fi
    done
    """
}
