(in-package :wilbur)

(defparameter *ex* "http://example.org/")
(defparameter *foaf* "http://xmlns.com/foaf/0.1/")

;; --- Helpers ---
(defun node-ex (name) (node (format nil "~A~A" *ex* name)))
(defun node-foaf (name) (node (format nil "~A~A" *foaf* name)))

;; --- Initialization ---
(defun init-kb ()
  (setf *db* (make-instance 'db))
  (format t "~&Loaded a fresh Triple Store.~%"))

;; --- Logic ---
(defun add-fact (s p o)
  (add-triple (db-make-triple *db* s p o)))

(defun get-facts (s p o)
  (db-query *db* s p o))

;; --- Inference Engine ---
(defun run-reasoner ()
  (let ((symmetric-type (node "http://www.w3.org/2002/07/owl#SymmetricProperty")))
    (dolist (triple (db-query *db* nil (node -rdf-type-uri-) symmetric-type))
      (let ((prop (triple-subject triple)))
        (dolist (fact (db-query *db* nil prop nil))
          (add-fact (triple-object fact) prop (triple-subject fact))))))
  (format t "~&Inference complete.~%"))

;; --- Social Graph Queries ---
(defun find-friends (node)
  "Return all subjects that have a foaf:knows relationship with NODE."
  (let ((knows (node-foaf "knows")))
    (mapcar #'triple-subject
            (db-query *db* nil knows node))))
