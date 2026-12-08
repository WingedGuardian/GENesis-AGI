Moved embedding disk-cache operations onto a dedicated worker so disk waits and eviction leave recall responsive. The cache now defaults to 1 GB with an install-level size setting.
