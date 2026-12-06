"""Per-area assembly that Application delegates to.

Each class builds one area's components from the Application it is handed.
Cached instances stay on Application and are built through its one build
lock, so every area reads the same shared components.
"""
